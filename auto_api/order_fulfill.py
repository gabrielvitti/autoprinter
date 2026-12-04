#!/usr/bin/env python3
"""Shopify order -> Liene print-queue fulfillment.

Bridges the existing autoprinter Shopify client (order fetch + labeling) with
our proven DB-inject print pipeline (auto_api.inject / plt_native).

Flow per order:
  1. fetch order by number/id -> list of generated-sheet asset URLs
     (Shopify metafield ``custom.generated_sheets`` + note-attribute fallback,
     exactly the sources the "normal" autoprinter run uses).
  2. for each sheet: download PNG (landscape 3530x1865 RGBA, alpha = die-cut),
     ROTATE 90deg CW -> portrait, resize to the device sheet 1200x2100,
     flatten over white -> print JPG, and native-cut PLT from the rotated
     alpha (dilation=-1.0, media_type=2030, kp=42.0 -- the confirmed recipe).
  3. stage each sheet into <container>/<uid>/printJob/<jobId>/ and (with
     --confirm) insert a pending(1) row into ht_device_kit.db so Liene prints it.
  4. reconcile: a sheet is "printed" when its jobs-table row disappears
     (completed(3), row+dir deleted); "failed" when the row lingers with
     jobState=5. When every sheet of an order is printed, tag the order
     "Stickers Printed" and set the print.printed metafield.

Nothing writes to the live DB or to Shopify unless you pass --confirm.

Test entrypoints (read-only unless noted):
  python -m auto_api.order_fulfill pull   --order 1784
  python -m auto_api.order_fulfill queue  --order 1784 [--confirm]
  python -m auto_api.order_fulfill watch  --order 1784 [--confirm]
  python -m auto_api.order_fulfill status
  python -m auto_api.order_fulfill reconcile --order 1784 [--confirm]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import requests
import yaml
from PIL import Image

REPO = Path(__file__).resolve().parents[1]
SRC_DIR = REPO / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from . import cut_registration, inject, plt_native, queue_monitor, supply_tracking
except ImportError:  # run as a script
    import cut_registration
    import inject
    import plt_native
    import queue_monitor
    import supply_tracking

from liene_bot.shopify import (
    AssetProgress,
    PrintProgress,
    ShopifyClient,
    ShopifyError,
    background_image_path_from_url,
    background_theme_from_url,
    build_order_query,
    build_printed_urls,
    compute_overall_status,
    parse_assets_metafield,
    parse_assets_note_attributes,
    parse_plan_value,
    parse_printed_urls_value,
    parse_progress_value,
    plan_payload,
    PrintAsset,
    progress_payload,
    reconcile_progress_assets,
    load_shopify_config,
)

CONFIG_PATH = REPO / "config.yaml"
LEDGER_DIR = Path(__file__).resolve().parent / "samples" / "order_jobs"
AUTO_API_STATE_PATH = Path(__file__).resolve().parent / "samples" / "runtime_state.json"
TIMING_DIR = Path(__file__).resolve().parent / "samples" / "print_timing"

# Device sheet the Liene S1 accepts (confirmed printing recipe).
OUT_W, OUT_H = 1200, 2100
NATIVE_DILATION = -1.0
NATIVE_MEDIA_TYPE = 2030
NATIVE_KP = 42.0

# Printer-safe frame inside the 1200x2100 (anamorphic) canvas. Our upstream
# order artwork is full-bleed, but the Liene app composes its sticker layer
# inside a fixed inset frame so the die-cut never reaches the unprintable
# margin. Measured directly from the app's own native sheets (alpha bbox
# L67 T91 R1131 B~2070) and validated against real cut envelopes: insetting to
# these margins keeps our cut within x<=6892 / y<=3912 device units, whereas
# full-bleed art overran to x=6983 / y=4094 and was physically clipped at the
# edges. Pixels in the OUT_W x OUT_H space.
SAFE_MARGIN_LEFT = 67
SAFE_MARGIN_TOP = 91
SAFE_MARGIN_RIGHT = 69
SAFE_MARGIN_BOTTOM = 34
MAX_AUTO_RETRIES = 3
MAINTENANCE_INTERVAL_SECONDS = 15 * 60
DEFAULT_ORDER_PREP_RETENTION_DAYS = 14
DEFAULT_DB_BACKUP_RETENTION_DAYS = 7
DEFAULT_LIENE_APP_SIZE_ALERT_GB = 20.0


# --------------------------------------------------------------------------- #
# config / client
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text())


def _cut_calibration_rows(cfg: dict) -> list[list[float]] | None:
    profile = (cfg.get("auto_api") or {}).get("cut_calibration_profile")
    if not profile:
        return None
    profile_path = CONFIG_PATH.parent / Path(profile).expanduser()
    return cut_registration.load_rows(profile_path)


def make_client(cfg: dict | None = None):
    cfg = cfg or load_config()
    sc = load_shopify_config(cfg)
    return ShopifyClient(sc), sc, cfg


def notify(cfg: dict, message: str, title: str = "Chibi Printer") -> None:
    """Best-effort push notification via the configured ntfy topic."""
    url = ((cfg.get("notifications") or {}).get("later_url") or "").strip()
    if not url:
        return
    try:
        requests.post(url, data=message.encode(), headers={"Title": title}, timeout=10)
    except Exception as exc:  # notifications must never break fulfillment
        print(f"  [notify] failed: {exc}")


class DaemonStopRequested(RuntimeError):
    pass


class HoldQStopMonitor:
    def __init__(self, *, hold_seconds: float = 1.5, poll_seconds: float = 0.1) -> None:
        self.hold_seconds = max(0.25, float(hold_seconds or 1.5))
        self.poll_seconds = max(0.05, float(poll_seconds or 0.1))
        self.stop_event = threading.Event()
        self._keyboard = None
        self._listener = None
        self._watcher = None
        self._lock = threading.Lock()
        self._pressed_since: float | None = None
        self.enabled = False

    def start(self) -> None:
        try:
            from pynput import keyboard  # type: ignore
        except Exception:
            self.enabled = False
            return

        self._keyboard = keyboard
        self.enabled = True

        def on_press(key) -> None:
            if getattr(key, "char", None) not in {"q", "Q"}:
                return
            with self._lock:
                if self._pressed_since is None:
                    self._pressed_since = time.time()

        def on_release(key) -> None:
            if getattr(key, "char", None) not in {"q", "Q"}:
                return
            with self._lock:
                self._pressed_since = None

        self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._listener.daemon = True
        self._listener.start()

        self._watcher = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher.start()

    def _watch_loop(self) -> None:
        while not self.stop_event.is_set():
            with self._lock:
                pressed_since = self._pressed_since
            if pressed_since is not None and time.time() - pressed_since >= self.hold_seconds:
                self.stop_event.set()
                return
            time.sleep(self.poll_seconds)

    def raise_if_stopped(self) -> None:
        if self.stop_event.is_set():
            raise DaemonStopRequested("Q was held; stopping daemon")

    def stop(self) -> None:
        self.stop_event.set()
        listener = self._listener
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# order fetch
# --------------------------------------------------------------------------- #
def fetch_order(client: ShopifyClient, sc, order_ref: str) -> tuple[dict, list[PrintAsset]]:
    """Return (order_node, assets) for a single order number/id.

    Mirrors the normal run: prefer the assets metafield, fall back to note
    attributes (customAttributes).
    """
    if order_ref.startswith("gid://"):
        node = client.get_order_by_id(order_ref, sc.assets_namespace, sc.assets_key)
    else:
        node = client.get_order_by_query(
            build_order_query(order_ref), sc.assets_namespace, sc.assets_key
        )
    if not node:
        raise SystemExit(f"Order not found: {order_ref}")

    assets = parse_assets_metafield(node.get("metafield"))
    if not assets:
        # fall back to note attributes
        if order_ref.startswith("gid://"):
            notes_node = client.get_order_by_id_with_notes(order_ref)
        else:
            notes_node = client.get_order_by_query_with_notes(build_order_query(order_ref))
        if notes_node:
            note_key = sc.assets_note_key or None
            assets, _ = parse_assets_note_attributes(
                notes_node.get("customAttributes"), preferred_key=note_key
            )
    return node, assets


def fetch_order_state(
    client: ShopifyClient,
    sc,
    order_ref: str,
) -> tuple[dict, list[PrintAsset], Optional[PrintProgress], list[str]]:
    order, assets = fetch_order(client, sc, order_ref)
    planned_assets = assets
    progress = None
    printed_urls: list[str] = []
    if not sc.use_metafields:
        return order, planned_assets, progress, printed_urls

    plan_node = client.get_order_metafield(order["id"], sc.plan_namespace, sc.plan_key)
    plan_meta = None if not plan_node else plan_node.get("metafield")
    if plan_meta:
        parsed_plan = parse_plan_value(plan_meta.get("value"))
        if parsed_plan:
            planned_assets = parsed_plan

    progress_node = client.get_order_metafield(
        order["id"], sc.progress_namespace, sc.progress_key
    )
    progress_meta = None if not progress_node else progress_node.get("metafield")
    progress = parse_progress_value(progress_meta.get("value") if progress_meta else None)

    printed_urls_node = client.get_order_metafield(
        order["id"], sc.printed_urls_namespace, sc.printed_urls_key
    )
    printed_urls_meta = (
        None if not printed_urls_node else printed_urls_node.get("metafield")
    )
    printed_urls = parse_printed_urls_value(
        printed_urls_meta.get("value") if printed_urls_meta else None
    )
    return order, planned_assets, progress, printed_urls


def _select_assets(
    assets: list[PrintAsset],
    *,
    limit: int = 0,
    asset_index: Optional[int] = None,
    match: str = "",
) -> list[PrintAsset]:
    selected = list(assets)
    if asset_index is not None:
        if asset_index < 0 or asset_index >= len(selected):
            raise SystemExit(f"Asset index out of range: {asset_index}")
        selected = [selected[asset_index]]
    if match:
        needle = match.strip().casefold()
        selected = [asset for asset in selected if needle in asset.url.casefold()]
        if not selected:
            raise SystemExit(f"No assets matched: {match}")
    if limit:
        selected = selected[:limit]
    return selected


def _apply_copies_override(
    assets: list[PrintAsset],
    *,
    copies: Optional[int] = None,
) -> list[PrintAsset]:
    if copies is None:
        return list(assets)
    qty = max(1, int(copies))
    if len(assets) != 1:
        raise SystemExit("--copies requires exactly one selected asset")
    asset = assets[0]
    return [PrintAsset(url=asset.url, quantity=qty)]


# --------------------------------------------------------------------------- #
# sheet preparation (download -> rotate -> resize -> jpg + native cut)
# --------------------------------------------------------------------------- #
@dataclass
class Sheet:
    url: str
    index: int
    quantity: int = 1
    printed_count: int = 0
    copy_index: int = 0
    copy_total: int = 1
    workdir: Optional[str] = None
    jpg: Optional[str] = None
    plt: Optional[str] = None
    theme: Optional[str] = None
    background: Optional[str] = None
    cut_points: int = 0
    cut_bounds: Optional[list[int]] = None
    job_id: Optional[int] = None
    db_row_id: Optional[int] = None
    file_path: Optional[str] = None
    status: str = "prepared"  # prepared | queued | pending | processing | printed | failed
    failure_reason: Optional[str] = None
    failed_at: Optional[str] = None
    failure_notified_at: Optional[str] = None
    fail_count: int = 0
    retry_count: int = 0
    retry_exhausted_notified_at: Optional[str] = None


@dataclass
class QueueClearResult:
    removed_rows: int
    removed_dirs: int
    cleared_file_paths: set[str]


@dataclass
class UntrackedQueueAlertState:
    active_supply_issue: Optional[str] = None
    active_failed_files: set[str] | None = None
    retry_counts: dict[str, int] | None = None
    exhausted_failed_files: set[str] | None = None

    def __post_init__(self) -> None:
        if self.active_failed_files is None:
            self.active_failed_files = set()
        if self.retry_counts is None:
            self.retry_counts = {}
        if self.exhausted_failed_files is None:
            self.exhausted_failed_files = set()


@dataclass
class RetryResult:
    retried_rows: int
    retried_files: list[str]


@dataclass
class TimedLap:
    sheet_index: int
    file_path: str
    url: str
    copies: int
    started_at: str
    finished_at: str
    duration_seconds: float


@dataclass
class TimedPrintReport:
    order_id: str
    order_name: str
    started_at: str
    finished_at: str
    laps: list[TimedLap]
    total_jobs: int
    total_copies: int
    report_path: Optional[str] = None

    @property
    def total_seconds(self) -> float:
        return sum(lap.duration_seconds for lap in self.laps)

    @property
    def average_job_seconds(self) -> float:
        return self.total_seconds / len(self.laps) if self.laps else 0.0

    @property
    def average_copy_seconds(self) -> float:
        return self.total_seconds / self.total_copies if self.total_copies else 0.0


@dataclass
class PendingOrderEstimate:
    order_id: str
    order_name: str
    created_at: Optional[str]
    remaining_jobs: int
    remaining_sheets: int


@dataclass
class UnfulfilledPrintEstimate:
    generated_at_local: str
    completion_at_local: str
    orders: list[PendingOrderEstimate]
    total_jobs: int
    total_sheets: int
    sheet_seconds: float
    refill_every_sheets: int
    refill_seconds: float
    refill_stops: int
    print_seconds: float
    refill_total_seconds: float
    total_seconds: float
    skipped_orders: list[dict[str, str]]


def _cut_bounds(plt_text: str) -> tuple[int, list[int] | None]:
    xs, ys = [], []
    for tok in plt_text.replace("IN VER0.1.0 KP42", "").split():
        t = tok.lstrip("UD").rstrip("@").strip()
        if "," in t:
            try:
                x, y = t.split(",")
                xs.append(int(x))
                ys.append(int(y))
            except ValueError:
                pass
    if not xs:
        return 0, None
    return len(xs), [min(xs), max(xs), min(ys), max(ys)]


def _render_sheet_jpg(foreground: Image.Image, background: Path, jpg: Path, *, make_preview: bool) -> None:
    if background.is_file():
        with Image.open(background) as image:
            base = image.convert("RGBA").resize((OUT_W, OUT_H), Image.Resampling.LANCZOS)
    else:
        base = Image.new("RGBA", (OUT_W, OUT_H), (255, 255, 255, 255))
    composed = Image.alpha_composite(base, foreground).convert("RGB")
    with tempfile.TemporaryDirectory(dir=jpg.parent) as tmp:
        rendered = Path(tmp) / jpg.name
        composed.save(rendered, quality=95)
        if make_preview:
            preview_name = f"{jpg.stem}_preview.jpg"
            composed.resize((OUT_W // 3, OUT_H // 3)).save(Path(tmp) / preview_name, quality=85)
            (Path(tmp) / preview_name).replace(jpg.with_name(preview_name))
        rendered.replace(jpg)


def prepare_sheet(
    url: str,
    index: int,
    workdir: Path,
    *,
    quantity: int = 1,
    rotate_cw: bool = True,
    make_preview: bool = True,
) -> Sheet:
    """Download a generated sheet and produce a device-ready JPG + cut PLT."""
    workdir.mkdir(parents=True, exist_ok=True)
    raw_png = workdir / f"sheet_{index}_src.png"

    resp = requests.get(url, timeout=60)
    if resp.status_code >= 400:
        raise RuntimeError(f"download failed {resp.status_code}: {url}")
    raw_png.write_bytes(resp.content)

    src = Image.open(raw_png).convert("RGBA")
    # landscape sticker grid -> portrait; ROTATE_270 == 90deg clockwise.
    # Only the grid is rotated; the themed background stays upright.
    rot = src.transpose(Image.Transpose.ROTATE_270 if rotate_cw else Image.Transpose.ROTATE_90)

    # Inset the (full-bleed) grid into the printer-safe frame instead of
    # stretching it edge-to-edge. Without this the die-cut reaches the
    # unprintable margin and stickers get clipped at the sheet edges. The
    # background stays full-bleed; only the sticker/cut layer is inset, exactly
    # as the Liene app composes its own sheets.
    inner_w = OUT_W - SAFE_MARGIN_LEFT - SAFE_MARGIN_RIGHT
    inner_h = OUT_H - SAFE_MARGIN_TOP - SAFE_MARGIN_BOTTOM
    content = rot.resize((inner_w, inner_h), Image.Resampling.LANCZOS)
    fg = Image.new("RGBA", (OUT_W, OUT_H), (0, 0, 0, 0))
    fg.alpha_composite(content, (SAFE_MARGIN_LEFT, SAFE_MARGIN_TOP))

    # keep the transparent grid PNG for the cut (alpha = die-cut mask)
    fg_png = workdir / f"sheet_{index}_fg.png"
    fg.save(fg_png)

    # themed background (NOT rotated), resized to the sheet, composited UNDER
    # the grid -- exactly the theme mapping the normal autoprinter run uses.
    theme = background_theme_from_url(url)
    bg_path = Path(background_image_path_from_url(url))
    jpg = workdir / f"sheet_{index}.jpg"
    _render_sheet_jpg(fg, bg_path, jpg, make_preview=make_preview)

    plt_text = plt_native.generate_from_file(
        image_path=fg_png,
        config_json=None,
        media_type=NATIVE_MEDIA_TYPE,
        dilation=NATIVE_DILATION,
        angle=0.0,
        kp=NATIVE_KP,
    )
    plt_path = workdir / f"sheet_{index}.plt"
    plt_path.write_text(plt_text)
    n_points, bounds = _cut_bounds(plt_text)

    return Sheet(
        url=url,
        index=index,
        quantity=quantity,
        workdir=str(workdir),
        jpg=str(jpg),
        plt=str(plt_path),
        theme=theme,
        background=str(bg_path) if bg_path.exists() else None,
        cut_points=n_points,
        cut_bounds=bounds,
    )


# --------------------------------------------------------------------------- #
# staging + queue (DB inject)
# --------------------------------------------------------------------------- #
def stage_sheet_job(
    jpg: Path, plt: Path, *, cut_calibration: list[list[float]] | None = None,
) -> tuple[int, Path]:
    """Stage a prepared sheet, applying calibration only to the queued cut path."""
    calibrated_plt = None
    if cut_calibration is not None:
        calibrated_plt = cut_registration.compensate_plt(plt.read_text(), cut_calibration)

    job_id = int(time.time() * 1000)
    jobdir = inject.APP_SUPPORT / inject.ACTIVE_USER_ID / "printJob" / str(job_id)
    jobdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(jpg, jobdir / f"{job_id}.jpg")
    cut_path = jobdir / "cut.plt"
    if calibrated_plt is None:
        shutil.copy2(plt, cut_path)
    else:
        cut_path.write_text(calibrated_plt)
    return job_id, jobdir


def queue_sheet(
    sheet: Sheet, *, confirm: bool, cut_calibration: list[list[float]] | None = None,
) -> Sheet:
    job_id, jobdir = stage_sheet_job(Path(sheet.jpg), Path(sheet.plt), cut_calibration=cut_calibration)
    copies = max(1, int(sheet.quantity) - int(sheet.printed_count))
    job_info = inject.build_job_info(job_id, jobdir, copies=copies)
    sheet.job_id = job_id
    sheet.file_path = job_info["filePath"]
    row_id, _ = inject.insert_job_row(job_info, confirm=confirm, preview_sql=False)
    sheet.db_row_id = row_id
    sheet.status = "queued" if confirm else "prepared"
    return sheet


def ensure_sheet_prepared(sheet: Sheet, workdir_root: Path) -> Sheet:
    jpg_path = Path(sheet.jpg) if sheet.jpg else None
    plt_path = Path(sheet.plt) if sheet.plt else None
    if jpg_path and plt_path and jpg_path.is_file() and plt_path.is_file():
        theme = background_theme_from_url(sheet.url)
        if theme == sheet.theme:
            return sheet
        foreground = jpg_path.with_name(f"{jpg_path.stem}_fg.png")
        if foreground.is_file():
            background = Path(background_image_path_from_url(sheet.url))
            preview = jpg_path.with_name(f"{jpg_path.stem}_preview.jpg")
            with Image.open(foreground) as image:
                _render_sheet_jpg(image.convert("RGBA"), background, jpg_path, make_preview=preview.is_file())
            sheet.theme = theme
            sheet.background = str(background) if background.is_file() else None
            return sheet
    prepared = prepare_sheet(
        sheet.url,
        sheet.index,
        workdir_root / str(sheet.index),
        quantity=1,
    )
    sheet.workdir = prepared.workdir
    sheet.jpg = prepared.jpg
    sheet.plt = prepared.plt
    sheet.theme = prepared.theme
    sheet.background = prepared.background
    sheet.cut_points = prepared.cut_points
    sheet.cut_bounds = prepared.cut_bounds
    return sheet


# --------------------------------------------------------------------------- #
# ledger (persist order<->job mapping for reconcile)
# --------------------------------------------------------------------------- #
def _ledger_path(order_name: str) -> Path:
    safe = order_name.replace("#", "").replace("/", "_")
    return LEDGER_DIR / f"{safe}.json"


def _prep_dir_path(order_name: str) -> Path:
    return LEDGER_DIR / f"{order_name.replace('#', '').replace('/', '_')}_prep"


def _timing_report_path(order_name: str) -> Path:
    safe = order_name.replace("#", "").replace("/", "_")
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return TIMING_DIR / f"{safe}_{ts}.json"


def save_ledger(
    order: dict,
    sheets: list[Sheet],
    confirm: bool,
    *,
    assets: Optional[list[PrintAsset]] = None,
    existing: Optional[dict] = None,
) -> Path:
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    path = _ledger_path(order["name"])
    payload = dict(existing or {})
    for key in ("daemon_ignore", "daemon_ignore_reason", "daemon_ignore_at"):
        payload.pop(key, None)
    payload.update(
        {
            "order_id": order["id"],
            "order_name": order["name"],
            "created_at": order.get("createdAt"),
            "queued_at": _now_iso() if confirm else payload.get("queued_at"),
            "confirmed": bool(payload.get("confirmed")) or confirm,
            "sheets": [asdict(s) for s in sheets],
        }
    )
    if assets is not None:
        payload["plan_assets"] = _asset_rows(assets)
    payload.setdefault("started_at", payload.get("queued_at") or _now_iso())
    payload.setdefault("plan_created_at", payload["started_at"])
    path.write_text(json.dumps(payload, indent=2))
    return path


def load_ledger(order_name: str) -> Optional[dict]:
    path = _ledger_path(order_name)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_local_pacific(dt: datetime) -> str:
    return dt.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d %I:%M:%S %p %Z")


def _remaining_sheet_copies(sheets: list[Sheet]) -> int:
    total = 0
    for sheet in sheets:
        total += max(0, int(sheet.quantity) - _sheet_printed_quantity(sheet))
    return total


def _remaining_sheet_jobs(sheets: list[Sheet]) -> int:
    return sum(1 for sheet in sheets if not _sheet_is_printed(sheet))


def _refill_stop_count(total_sheets: int, refill_every_sheets: int) -> int:
    if total_sheets <= 0 or refill_every_sheets <= 0:
        return 0
    return max(0, (int(total_sheets) - 1) // int(refill_every_sheets))


def estimate_unfulfilled_prints(
    client: ShopifyClient,
    sc,
    *,
    limit: int,
    require_tags: list[str],
    exclude_tags: list[str],
    fulfillment_status: str,
    sheet_seconds: float,
    refill_every_sheets: int,
    refill_seconds: float,
) -> UnfulfilledPrintEstimate:
    orders = client.list_orders_with_note_attributes(limit)
    orders.sort(key=lambda order: str(order.get("createdAt") or ""))

    required_tag_set = {_normalize_tag_value(tag) for tag in require_tags if tag.strip()}
    excluded_tag_set = {_normalize_tag_value(tag) for tag in exclude_tags if tag.strip()}
    desired_status = _normalize_fulfillment_status(fulfillment_status) if fulfillment_status else ""

    pending_orders: list[PendingOrderEstimate] = []
    skipped_orders: list[dict[str, str]] = []
    total_jobs = 0
    total_sheets = 0

    for order in orders:
        if _remote_order_skip_reason(order, printed_tag=getattr(sc, "printed_tag", "")):
            continue
        tags = _normalize_tag_list(order.get("tags"))
        tag_set = {_normalize_tag_value(tag) for tag in tags}
        if required_tag_set and not required_tag_set.issubset(tag_set):
            continue
        if excluded_tag_set and tag_set.intersection(excluded_tag_set):
            continue
        if desired_status:
            actual_status = _normalize_fulfillment_status(order.get("displayFulfillmentStatus") or "")
            if actual_status != desired_status:
                continue

        try:
            order_state, assets, progress, printed_urls = fetch_order_state(client, sc, order["id"])
        except ShopifyError as exc:
            if _is_transient_shopify_error(exc):
                skipped_orders.append(
                    {
                        "order_id": str(order.get("id") or ""),
                        "order_name": str(order.get("name") or ""),
                        "error": str(exc),
                    }
                )
                continue
            raise

        if not assets:
            continue

        existing = load_ledger(order_state["name"])
        sheets = _merge_plan_with_existing(assets, existing, progress, printed_urls)
        _reindex_sheets(sheets)
        remaining_jobs = _remaining_sheet_jobs(sheets)
        remaining_sheets = _remaining_sheet_copies(sheets)
        if remaining_sheets <= 0:
            continue

        pending_orders.append(
            PendingOrderEstimate(
                order_id=order_state["id"],
                order_name=order_state["name"],
                created_at=order_state.get("createdAt"),
                remaining_jobs=remaining_jobs,
                remaining_sheets=remaining_sheets,
            )
        )
        total_jobs += remaining_jobs
        total_sheets += remaining_sheets

    now_local = datetime.now(ZoneInfo("America/Los_Angeles"))
    refill_stops = _refill_stop_count(total_sheets, refill_every_sheets)
    print_seconds = max(0.0, float(sheet_seconds)) * total_sheets
    refill_total_seconds = max(0.0, float(refill_seconds)) * refill_stops
    total_seconds = print_seconds + refill_total_seconds
    completion_local = now_local + timedelta(seconds=total_seconds)

    return UnfulfilledPrintEstimate(
        generated_at_local=_format_local_pacific(now_local),
        completion_at_local=_format_local_pacific(completion_local),
        orders=pending_orders,
        total_jobs=total_jobs,
        total_sheets=total_sheets,
        sheet_seconds=max(0.0, float(sheet_seconds)),
        refill_every_sheets=max(1, int(refill_every_sheets)),
        refill_seconds=max(0.0, float(refill_seconds)),
        refill_stops=refill_stops,
        print_seconds=print_seconds,
        refill_total_seconds=refill_total_seconds,
        total_seconds=total_seconds,
        skipped_orders=skipped_orders,
    )


def _save_timed_print_report(report: TimedPrintReport) -> Path:
    TIMING_DIR.mkdir(parents=True, exist_ok=True)
    path = _timing_report_path(report.order_name)
    payload = {
        "order_id": report.order_id,
        "order_name": report.order_name,
        "started_at": report.started_at,
        "finished_at": report.finished_at,
        "total_jobs": report.total_jobs,
        "total_copies": report.total_copies,
        "total_seconds": report.total_seconds,
        "average_job_seconds": report.average_job_seconds,
        "average_copy_seconds": report.average_copy_seconds,
        "laps": [asdict(lap) for lap in report.laps],
    }
    path.write_text(json.dumps(payload, indent=2))
    report.report_path = str(path)
    return path


def clear_order_local_state(
    order_name: str,
    *,
    confirm: bool,
) -> dict[str, Any]:
    ledger_path = _ledger_path(order_name)
    prep_dir = _prep_dir_path(order_name)
    summary = {
        "order_name": order_name,
        "queue_rows_removed": 0,
        "queue_dirs_removed": 0,
        "ledger_removed": False,
        "prep_removed": False,
        "ledger_path": str(ledger_path),
        "prep_dir": str(prep_dir),
    }

    if not confirm:
        return summary

    queue_clear_result = clear_live_queue()
    summary["queue_rows_removed"] = queue_clear_result.removed_rows
    summary["queue_dirs_removed"] = queue_clear_result.removed_dirs

    if ledger_path.exists():
        ledger_path.unlink()
        summary["ledger_removed"] = True
    if prep_dir.exists():
        shutil.rmtree(prep_dir)
        summary["prep_removed"] = True
    return summary


def _normalize_tag_value(tag: str) -> str:
    return (tag or "").strip().casefold()


def _normalize_tag_list(tags: Any) -> list[str]:
    if isinstance(tags, str):
        return [tag.strip() for tag in tags.split(",") if tag.strip()]
    if isinstance(tags, (list, tuple, set)):
        out: list[str] = []
        for item in tags:
            if not item:
                continue
            text = str(item).strip()
            if text:
                out.append(text)
        return out
    return []


def _normalize_fulfillment_status(value: str) -> str:
    return (value or "").strip().replace(" ", "_").replace("-", "_").casefold()


def _iter_ledgers() -> list[dict]:
    if not LEDGER_DIR.exists():
        return []
    ledgers: list[dict] = []
    for path in sorted(LEDGER_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if isinstance(data, dict):
            ledgers.append(data)
    return ledgers


def _active_confirmed_ledgers() -> list[dict]:
    active: list[dict] = []
    for ledger in _iter_ledgers():
        if not ledger.get("confirmed"):
            continue
        if ledger.get("daemon_ignore"):
            continue
        if _order_is_terminal(ledger):
            continue
        active.append(ledger)
    active.sort(key=lambda item: str(item.get("started_at") or item.get("queued_at") or ""))
    return active


def _order_tag_set(order: dict[str, Any]) -> set[str]:
    return {_normalize_tag_value(tag) for tag in _normalize_tag_list(order.get("tags"))}


def _remote_order_skip_reason(order: dict[str, Any], *, printed_tag: str) -> Optional[str]:
    cancelled_at = str(order.get("cancelledAt") or "").strip()
    if cancelled_at:
        return f"remote order is cancelled ({cancelled_at})"
    closed_at = str(order.get("closedAt") or "").strip()
    if closed_at:
        return f"remote order is closed ({closed_at})"
    normalized_printed_tag = _normalize_tag_value(printed_tag)
    if normalized_printed_tag and normalized_printed_tag in _order_tag_set(order):
        return f"remote order already has tag {printed_tag!r}"
    return None


def _write_daemon_ignored_ledger(ledger: dict, reason: str) -> None:
    ledger["daemon_ignore"] = True
    ledger["daemon_ignore_reason"] = reason
    ledger["daemon_ignore_at"] = _now_iso()
    _write_ledger(ledger["order_name"], ledger)


def _maybe_disable_stale_active_ledger(
    ledger: dict,
    *,
    client: ShopifyClient,
    sc,
) -> Optional[str]:
    try:
        order, assets, progress, printed_urls = fetch_order_state(client, sc, ledger["order_id"])
    except Exception:
        return None

    reason = _remote_order_skip_reason(order, printed_tag=getattr(sc, "printed_tag", ""))
    if reason:
        _write_daemon_ignored_ledger(ledger, reason)
        return reason

    if assets:
        sheets = _merge_plan_with_existing(assets, ledger, progress, printed_urls)
        _reindex_sheets(sheets)
        if not any(not _sheet_is_printed(sheet) for sheet in sheets):
            reason = "remote progress shows all sheets printed"
            _write_daemon_ignored_ledger(ledger, reason)
            return reason
    return None


def _safe_order_slug(order_name: str) -> str:
    return str(order_name or "").replace("#", "").replace("/", "_")


def _load_runtime_state() -> dict[str, Any]:
    if not AUTO_API_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(AUTO_API_STATE_PATH.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_runtime_state(state: dict[str, Any]) -> None:
    AUTO_API_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    AUTO_API_STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True))


def _directory_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        root_path = Path(root)
        for name in files:
            file_path = root_path / name
            try:
                if file_path.is_file():
                    total += file_path.stat().st_size
            except OSError:
                continue
    return total


def _prune_files_older_than(paths: list[Path], cutoff_ts: float) -> int:
    removed = 0
    for path in paths:
        try:
            if not path.exists():
                continue
            if path.stat().st_mtime >= cutoff_ts:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _cleanup_repo_logs(log_dir: Path, retention_days: int) -> int:
    if retention_days <= 0 or not log_dir.is_dir():
        return 0
    cutoff_ts = time.time() - max(retention_days, 0) * 86400
    return _prune_files_older_than(
        [*log_dir.glob("*.log"), *log_dir.glob("*.log.*"), *log_dir.glob("screenshots/*.png")],
        cutoff_ts,
    )


def _truncate_oversized_repo_logs(log_dir: Path) -> int:
    if not log_dir.is_dir():
        return 0
    max_bytes = 5 * 1024 * 1024
    keep_bytes = 1 * 1024 * 1024
    truncated = 0
    for path in log_dir.glob("*.log"):
        if path.name[:4].isdigit() and path.name[4:5] == "-":
            continue
        try:
            size = path.stat().st_size
            if size <= max_bytes:
                continue
            with path.open("rb") as fh:
                fh.seek(size - keep_bytes)
                tail = fh.read()
            with path.open("wb") as fh:
                fh.write(tail)
            truncated += 1
        except OSError:
            continue
    return truncated


def _cleanup_liene_app_logs(app_log_dir: Path, keep_files: int) -> int:
    if keep_files <= 0 or not app_log_dir.is_dir():
        return 0
    files = [path for path in app_log_dir.glob("*.log") if path.is_file()]
    if len(files) <= keep_files:
        return 0
    files.sort(key=lambda path: path.stat().st_mtime)
    removed = 0
    for old in files[:-keep_files]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _cleanup_db_backups(retention_days: int) -> int:
    cutoff_ts = time.time() - max(retention_days, 0) * 86400
    backup_paths = sorted(inject.DB_PATH.parent.glob("ht_device_kit.db.bak.*"))
    return _prune_files_older_than(backup_paths, cutoff_ts)


def _cleanup_completed_order_preps(retention_days: int) -> int:
    if not LEDGER_DIR.exists():
        return 0
    cutoff_ts = time.time() - max(retention_days, 0) * 86400
    removed = 0
    ledger_files = {path.stem: path for path in LEDGER_DIR.glob("*.json")}
    for ledger_path in ledger_files.values():
        try:
            ledger = json.loads(ledger_path.read_text())
        except Exception:
            continue
        if not isinstance(ledger, dict) or not ledger.get("all_printed"):
            continue
        prep_dir = LEDGER_DIR / f"{_safe_order_slug(ledger.get('order_name', ledger_path.stem))}_prep"
        removed += _prune_files_older_than([prep_dir], cutoff_ts)

    orphan_preps = [
        path
        for path in LEDGER_DIR.glob("*_prep")
        if path.is_dir() and (path.name[:-5] not in ledger_files)
    ]
    removed += _prune_files_older_than(orphan_preps, cutoff_ts)
    return removed


def _monitor_liene_app_size(cfg: dict, state: dict[str, Any]) -> dict[str, Any]:
    auto_api_cfg = cfg.get("auto_api") or {}
    threshold_gb = float(
        auto_api_cfg.get("liene_app_size_alert_gb", DEFAULT_LIENE_APP_SIZE_ALERT_GB)
        or DEFAULT_LIENE_APP_SIZE_ALERT_GB
    )
    target_path = Path(
        str(auto_api_cfg.get("liene_app_size_path") or inject.CONTAINER)
    ).expanduser()
    size_bytes = _directory_size_bytes(target_path)
    threshold_bytes = int(threshold_gb * (1024 ** 3))
    alerts = state.setdefault("alerts", {})
    was_above = bool(alerts.get("liene_app_size_above_threshold"))
    is_above = threshold_bytes > 0 and size_bytes >= threshold_bytes
    changed = False

    if is_above and not was_above:
        size_gb = size_bytes / (1024 ** 3)
        notify(
            cfg,
            f"Liene app data is {size_gb:.2f}GB, above the {threshold_gb:.1f}GB threshold",
        )
        alerts["liene_app_size_above_threshold"] = True
        alerts["liene_app_size_alerted_at"] = _now_iso()
        changed = True
    elif not is_above and was_above:
        alerts["liene_app_size_above_threshold"] = False
        alerts["liene_app_size_cleared_at"] = _now_iso()
        changed = True

    alerts["liene_app_size_bytes"] = int(size_bytes)
    alerts["liene_app_size_threshold_bytes"] = int(threshold_bytes)
    alerts["liene_app_size_path"] = str(target_path)
    return {
        "liene_app_size_bytes": int(size_bytes),
        "liene_app_size_threshold_bytes": int(threshold_bytes),
        "liene_app_size_alert_state_changed": int(changed),
    }


def run_maintenance(cfg: dict) -> dict[str, int]:
    logging_cfg = cfg.get("logging") or {}
    app_storage_cfg = cfg.get("app_storage") or {}
    log_dir = Path(str(logging_cfg.get("log_dir") or "~/.liene_bot/logs")).expanduser()
    log_retention_days = int(logging_cfg.get("retention_days", 2) or 2)
    app_log_dir = Path(
        str(
            app_storage_cfg.get("app_log_dir")
            or "~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos"
        )
    ).expanduser()
    app_log_keep_files = int(app_storage_cfg.get("app_log_keep_files", 30) or 30)
    order_prep_retention_days = int(
        cfg.get("auto_api", {}).get("order_prep_retention_days", DEFAULT_ORDER_PREP_RETENTION_DAYS)
        or DEFAULT_ORDER_PREP_RETENTION_DAYS
    )
    db_backup_retention_days = int(
        cfg.get("auto_api", {}).get("db_backup_retention_days", DEFAULT_DB_BACKUP_RETENTION_DAYS)
        or DEFAULT_DB_BACKUP_RETENTION_DAYS
    )
    state = _load_runtime_state()
    summary = {
        "repo_logs_removed": _cleanup_repo_logs(log_dir, log_retention_days),
        "repo_logs_truncated": _truncate_oversized_repo_logs(log_dir),
        "app_logs_removed": _cleanup_liene_app_logs(app_log_dir, app_log_keep_files),
        "db_backups_removed": _cleanup_db_backups(db_backup_retention_days),
        "completed_preps_removed": _cleanup_completed_order_preps(order_prep_retention_days),
    }
    summary.update(_monitor_liene_app_size(cfg, state))
    _save_runtime_state(state)
    return summary


def _asset_rows(assets: list[PrintAsset]) -> list[dict[str, Any]]:
    return [{"url": asset.url, "quantity": int(asset.quantity)} for asset in assets if asset.url]


def _parse_asset_rows(rows: list[dict[str, Any]] | None) -> list[PrintAsset]:
    assets: list[PrintAsset] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url", "")).strip()
        if not url:
            continue
        assets.append(PrintAsset(url=url, quantity=max(1, int(row.get("quantity", 1) or 1))))
    return assets


def _sheet_key(sheet: dict[str, Any] | Sheet) -> tuple[str, int]:
    if isinstance(sheet, Sheet):
        return (sheet.url, int(sheet.index))
    return (str(sheet.get("url", "")), int(sheet.get("index", 0) or 0))


def _normalize_sheet_dicts(
    raw_sheets: list[dict[str, Any]],
    assets: Optional[list[PrintAsset]] = None,
) -> list[dict[str, Any]]:
    planned_quantities = {asset.url: max(1, int(asset.quantity)) for asset in (assets or []) if asset.url}
    grouped_rows: dict[str, list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    for raw in raw_sheets:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        url = str(row.get("url", "")).strip()
        if not url:
            passthrough.append(row)
            continue
        grouped_rows.setdefault(url, []).append(row)

    normalized: list[dict[str, Any]] = []
    for url, rows in grouped_rows.items():
        rows.sort(key=lambda item: (int(item.get("index", 0) or 0), int(item.get("copy_index", 0) or 0)))
        first = rows[0]
        active = next(
            (
                row
                for row in rows
                if str(row.get("status") or "") != "printed"
                and (
                    row.get("file_path")
                    or row.get("job_id") is not None
                    or row.get("db_row_id") is not None
                )
            ),
            None,
        )
        source = active or first
        printed_count = max(
            max(int(row.get("printed_count", 0) or 0) for row in rows),
            sum(1 for row in rows if str(row.get("status") or "") == "printed"),
        )
        quantity = planned_quantities.get(url)
        if quantity is None:
            quantity = max(
                max(int(row.get("quantity", 1) or 1) for row in rows),
                max(int(row.get("copy_total", 1) or 1) for row in rows),
                printed_count,
                len(rows),
            )
        quantity = max(1, int(quantity))

        statuses = {str(row.get("status") or "") for row in rows}
        if printed_count >= quantity:
            status = "printed"
        elif "failed" in statuses:
            status = "failed"
        elif "processing" in statuses:
            status = "processing"
        elif statuses.intersection({"queued", "pending"}):
            status = "pending"
        else:
            status = str(source.get("status") or "prepared")
            if status == "printed":
                status = "prepared"

        failure_row = next((row for row in rows if row.get("failure_reason")), None)
        normalized.append(
            {
                "url": url,
                "index": int(source.get("index", first.get("index", 0)) or 0),
                "quantity": quantity,
                "printed_count": min(printed_count, quantity),
                "copy_index": 0,
                "copy_total": quantity,
                "workdir": source.get("workdir"),
                "jpg": source.get("jpg"),
                "plt": source.get("plt"),
                "theme": source.get("theme"),
                "background": source.get("background"),
                "cut_points": int(source.get("cut_points", 0) or 0),
                "cut_bounds": source.get("cut_bounds"),
                "job_id": source.get("job_id") if status != "printed" else None,
                "db_row_id": source.get("db_row_id") if status != "printed" else None,
                "file_path": source.get("file_path") if status != "printed" else None,
                "status": status,
                "failure_reason": (failure_row or source).get("failure_reason"),
                "failed_at": (failure_row or source).get("failed_at"),
                "failure_notified_at": (failure_row or source).get("failure_notified_at"),
                "fail_count": max(int(row.get("fail_count", 0) or 0) for row in rows),
                "retry_count": max(int(row.get("retry_count", 0) or 0) for row in rows),
                "retry_exhausted_notified_at": (failure_row or source).get(
                    "retry_exhausted_notified_at"
                ),
            }
        )

    normalized.extend(passthrough)
    normalized.sort(key=lambda item: (int(item.get("index", 0) or 0), str(item.get("url", ""))))
    return normalized


def _build_plan_sheets(assets: list[PrintAsset]) -> list[Sheet]:
    sheets: list[Sheet] = []
    for index, asset in enumerate(assets):
        qty = max(1, int(asset.quantity))
        sheets.append(
            Sheet(
                url=asset.url,
                index=index,
                quantity=qty,
                printed_count=0,
                copy_index=0,
                copy_total=qty,
                status="prepared",
            )
        )
    return sheets


def _remote_printed_counts(
    assets: list[PrintAsset],
    progress: Optional[PrintProgress],
    printed_urls: list[str],
) -> dict[str, int]:
    asset_quantities = {asset.url: max(1, int(asset.quantity)) for asset in assets if asset.url}
    counts: dict[str, int] = {}
    if progress:
        for asset in progress.assets:
            if not asset.url:
                continue
            counts[asset.url] = max(counts.get(asset.url, 0), int(asset.printed))
    for url in printed_urls:
        if not url:
            continue
        counts[url] = max(counts.get(url, 0), asset_quantities.get(url, 1))
    for asset in assets:
        if asset.url not in counts:
            counts[asset.url] = 0
    return counts


def _apply_remote_progress_to_sheets(
    sheets: list[Sheet],
    remote_printed: dict[str, int],
) -> None:
    for sheet in sheets:
        printed_count = min(sheet.quantity, max(sheet.printed_count, int(remote_printed.get(sheet.url, 0) or 0)))
        if printed_count <= sheet.printed_count:
            continue
        sheet.printed_count = printed_count
        if sheet.printed_count >= sheet.quantity:
            sheet.status = "printed"
            sheet.job_id = None
            sheet.db_row_id = None
            sheet.file_path = None
            sheet.failure_reason = None
            sheet.failed_at = None
            sheet.failure_notified_at = None
            sheet.retry_exhausted_notified_at = None


def _merge_plan_with_existing(
    assets: list[PrintAsset],
    existing_ledger: Optional[dict],
    progress: Optional[PrintProgress],
    printed_urls: list[str],
) -> list[Sheet]:
    base_sheets = _build_plan_sheets(assets)
    existing_rows = _normalize_sheet_dicts((existing_ledger or {}).get("sheets") or [], assets)
    existing_by_key = {_sheet_key(row): row for row in existing_rows}
    merged: list[Sheet] = []
    for base in base_sheets:
        row = existing_by_key.get(_sheet_key(base))
        if row:
            merged.append(
                Sheet(
                    url=base.url,
                    index=int(row.get("index", base.index)),
                    quantity=max(1, int(row.get("quantity", base.quantity) or base.quantity)),
                    printed_count=min(
                        max(0, int(row.get("printed_count", 0) or 0)),
                        max(1, int(row.get("quantity", base.quantity) or base.quantity)),
                    ),
                    copy_index=0,
                    copy_total=max(1, int(row.get("copy_total", base.quantity) or base.quantity)),
                    workdir=row.get("workdir"),
                    jpg=row.get("jpg"),
                    plt=row.get("plt"),
                    theme=row.get("theme"),
                    background=row.get("background"),
                    cut_points=int(row.get("cut_points", 0) or 0),
                    cut_bounds=row.get("cut_bounds"),
                    job_id=row.get("job_id"),
                    db_row_id=row.get("db_row_id"),
                    file_path=row.get("file_path"),
                    status=str(row.get("status", base.status)),
                    failure_reason=row.get("failure_reason"),
                    failed_at=row.get("failed_at"),
                    failure_notified_at=row.get("failure_notified_at"),
                    fail_count=int(row.get("fail_count", 0) or 0),
                    retry_count=int(row.get("retry_count", 0) or 0),
                    retry_exhausted_notified_at=row.get("retry_exhausted_notified_at"),
                )
            )
        else:
            merged.append(base)
    _apply_remote_progress_to_sheets(
        merged,
        _remote_printed_counts(assets, progress, printed_urls),
    )
    return merged


def _sheet_sort_key(sheet: Sheet) -> tuple[int, int, str]:
    return (int(sheet.index), 0, sheet.url)


def _sheet_printed_quantity(sheet: Sheet | dict[str, Any]) -> int:
    if isinstance(sheet, Sheet):
        if int(sheet.printed_count) > 0:
            return min(int(sheet.quantity), int(sheet.printed_count))
        return int(sheet.quantity) if sheet.status == "printed" else 0
    printed_count = int(sheet.get("printed_count", 0) or 0)
    quantity = max(1, int(sheet.get("quantity", 1) or 1))
    if printed_count > 0:
        return min(quantity, printed_count)
    return quantity if sheet.get("status") == "printed" else 0


def _sheet_is_printed(sheet: Sheet) -> bool:
    return _sheet_printed_quantity(sheet) >= int(sheet.quantity)


def _reindex_sheets(sheets: list[Sheet]) -> None:
    for idx, sheet in enumerate(sorted(sheets, key=_sheet_sort_key)):
        sheet.index = idx


def _reset_sheet_for_requeue(sheet: Sheet) -> None:
    if _sheet_is_printed(sheet):
        return
    sheet.job_id = None
    sheet.db_row_id = None
    sheet.file_path = None
    sheet.status = "prepared"
    sheet.failure_reason = None
    sheet.failed_at = None
    sheet.failure_notified_at = None
    sheet.retry_exhausted_notified_at = None


def clear_live_queue() -> QueueClearResult:
    rows = _read_jobs_rows()
    cleared_file_paths: set[str] = set()
    for _rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            continue
        file_path = str(info.get("filePath") or "").strip()
        if file_path:
            cleared_file_paths.add(file_path)

    inject.backup_db()
    conn = sqlite3.connect(str(inject.DB_PATH))
    try:
        conn.execute("DELETE FROM jobs")
        conn.commit()
    finally:
        conn.close()

    queue_root = inject.APP_SUPPORT / inject.ACTIVE_USER_ID / "printJob"
    dirs_to_remove: set[Path] = set()
    for file_path in cleared_file_paths:
        dirs_to_remove.add(Path(file_path).expanduser().parent)
    if queue_root.exists():
        for child in queue_root.iterdir():
            if child.is_dir():
                dirs_to_remove.add(child)

    removed_dirs = 0
    for jobdir in sorted(dirs_to_remove):
        if not jobdir.exists():
            continue
        shutil.rmtree(jobdir)
        removed_dirs += 1

    return QueueClearResult(
        removed_rows=len(rows),
        removed_dirs=removed_dirs,
        cleared_file_paths=cleared_file_paths,
    )


def _progress_assets_from_sheets(
    assets: list[PrintAsset],
    sheets: list[Sheet],
) -> list[AssetProgress]:
    by_url: dict[str, list[Sheet]] = {}
    for sheet in sheets:
        by_url.setdefault(sheet.url, []).append(sheet)

    merged = reconcile_progress_assets(assets, None)
    out: list[AssetProgress] = []
    for asset in merged:
        grouped = sorted(by_url.get(asset.url, []), key=_sheet_sort_key)
        printed = max((_sheet_printed_quantity(sheet) for sheet in grouped), default=0)
        error = next((sheet.failure_reason for sheet in grouped if sheet.failure_reason), None)
        last_attempt_at = None
        if grouped:
            last_attempt_at = max(
                [
                    ts
                    for ts in (
                        sheet.failed_at for sheet in grouped if getattr(sheet, "failed_at", None)
                    )
                    if ts
                ],
                default=None,
            )
        if printed >= asset.quantity:
            status = "printed"
        elif any(sheet.status == "failed" for sheet in grouped):
            status = "failed"
        elif any(sheet.status == "processing" for sheet in grouped):
            status = "processing"
        elif any(sheet.status in {"pending", "queued"} for sheet in grouped):
            status = "pending"
        else:
            status = "pending"
        out.append(
            AssetProgress(
                url=asset.url,
                quantity=asset.quantity,
                printed=min(printed, asset.quantity),
                status=status,
                error=error,
                last_attempt_at=last_attempt_at,
            )
        )
    return out


def _failed_print_rows(ledger: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sheet in ledger.get("sheets", []):
        if _sheet_printed_quantity(sheet) >= int(sheet.get("quantity", 1) or 1):
            continue
        fail_count = int(sheet.get("fail_count", 0) or 0)
        retry_count = int(sheet.get("retry_count", 0) or 0)
        if sheet.get("status") == "failed" and fail_count <= 0:
            fail_count = 1
        if fail_count <= 0 and retry_count <= 0 and sheet.get("status") != "failed":
            continue
        out.append(
            {
                "index": int(sheet.get("index", 0) or 0),
                "url": sheet.get("url"),
                "file_path": sheet.get("file_path"),
                "status": sheet.get("status"),
                "printed_count": int(sheet.get("printed_count", 0) or 0),
                "quantity": int(sheet.get("quantity", 1) or 1),
                "failure_reason": sheet.get("failure_reason"),
                "failed_at": sheet.get("failed_at"),
                "fail_count": fail_count,
                "retry_count": retry_count,
            }
        )
    out.sort(key=lambda row: (int(row.get("index", 0) or 0), str(row.get("url") or "")))
    return out


def _refresh_failed_prints_summary(ledger: dict) -> bool:
    next_rows = _failed_print_rows(ledger)
    if ledger.get("failed_prints") == next_rows:
        return False
    ledger["failed_prints"] = next_rows
    return True


def _sync_shopify_tracking(
    order: dict,
    assets: list[PrintAsset],
    ledger: dict,
    *,
    client: ShopifyClient,
    sc,
) -> None:
    if not sc.use_metafields:
        return
    started_at = ledger.get("started_at") or ledger.get("queued_at") or _now_iso()
    updated_at = _now_iso()
    progress_assets = _progress_assets_from_sheets(
        assets,
        [Sheet(**sheet) if isinstance(sheet, dict) else sheet for sheet in ledger.get("sheets", [])],
    )
    running = not ledger.get("all_printed") and not _order_is_terminal(ledger)
    status = compute_overall_status(progress_assets, running=running)
    client.set_plan(
        order["id"],
        sc.plan_namespace,
        sc.plan_key,
        plan_payload(assets, ledger.get("plan_created_at") or started_at),
    )
    client.set_progress(
        order["id"],
        sc.progress_namespace,
        sc.progress_key,
        progress_payload(progress_assets, status, started_at, updated_at),
    )
    client.set_printed_urls(
        order["id"],
        sc.printed_urls_namespace,
        sc.printed_urls_key,
        build_printed_urls(progress_assets),
    )
    ledger["progress_status"] = status
    ledger["started_at"] = started_at
    ledger["updated_at"] = updated_at
    ledger.setdefault("plan_assets", _asset_rows(assets))
    ledger.setdefault("plan_created_at", started_at)


def _is_transient_shopify_error(exc: Exception) -> bool:
    if not isinstance(exc, ShopifyError):
        return False
    text = str(exc)
    lowered = text.casefold()
    return (
        "internal_server_error" in lowered
        or "something went wrong on our end" in lowered
        or "http 500" in lowered
        or "http 502" in lowered
        or "http 503" in lowered
        or "http 504" in lowered
    )


def _safe_sync_shopify_tracking(
    order: dict,
    assets: list[PrintAsset],
    ledger: dict,
    *,
    client: ShopifyClient,
    sc,
    context: str,
) -> bool:
    try:
        _sync_shopify_tracking(order, assets, ledger, client=client, sc=sc)
        ledger.pop("shopify_sync_error", None)
        return True
    except Exception as exc:
        ledger["shopify_sync_error"] = str(exc)
        print(f"  {context}: Shopify sync warning: {exc}")
        return False


def _update_runtime_sheet_statuses(sheets: list[Sheet], rows: list[tuple[int, str]]) -> None:
    for sheet in sheets:
        if sheet.status == "printed" or not sheet.file_path:
            continue
        runtime_status = classify_job(sheet.file_path, rows)
        if runtime_status == "printed" and sheet.status in {"prepared", "failed"}:
            continue
        sheet.status = runtime_status
        if runtime_status == "printed":
            sheet.printed_count = max(sheet.printed_count, sheet.quantity)
            sheet.failure_reason = None
            sheet.failed_at = None
            sheet.failure_notified_at = None
            sheet.retry_exhausted_notified_at = None
            sheet.job_id = None
            sheet.db_row_id = None
            sheet.file_path = None


def _write_ledger(order_name: str, ledger: dict) -> None:
    _ledger_path(order_name).write_text(json.dumps(ledger, indent=2))


def _order_is_terminal(ledger: dict) -> bool:
    sheets = ledger.get("sheets", [])
    return bool(sheets) and all(
        _sheet_printed_quantity(sheet) >= int(sheet.get("quantity", 1) or 1)
        or sheet.get("status") == "failed"
        for sheet in sheets
    )


def _sheet_counts(ledger: dict) -> tuple[int, int]:
    sheets = ledger.get("sheets", [])
    printed = sum(
        _sheet_printed_quantity(s)
        for s in sheets
    )
    failed = sum(
        max(0, int(s.get("quantity", 1) or 1) - _sheet_printed_quantity(s))
        for s in sheets
        if s.get("status") == "failed"
    )
    return printed, failed


def _sheet_total_quantity(sheets: list[Sheet] | list[dict[str, Any]]) -> int:
    total = 0
    for sheet in sheets:
        if isinstance(sheet, Sheet):
            total += max(1, int(sheet.quantity))
        else:
            total += max(1, int(sheet.get("quantity", 1) or 1))
    return total


def _record_supply_issue(
    ledger: dict,
    *,
    cfg: dict,
    recent_log_lines: list[str],
    tesseract_path: str,
) -> bool:
    reason = queue_monitor.describe_supply_issue(
        recent_log_lines,
        tesseract_path=tesseract_path,
    )
    if not reason:
        return False

    seen = set(ledger.get("supply_alerts") or [])
    if reason in seen:
        return False

    notify(cfg, f"{ledger['order_name']}: {reason}")
    ledger.setdefault("supply_alerts", []).append(reason)
    ledger.setdefault("supply_alert_events", []).append(
        {"reason": reason, "notified_at": _now_iso()}
    )
    return True


def _label_order_if_complete(ledger: dict, *, confirm: bool) -> bool:
    sheets = ledger.get("sheets", [])
    all_printed = bool(sheets) and all(
        _sheet_printed_quantity(sheet) >= int(sheet.get("quantity", 1) or 1)
        for sheet in sheets
    )
    any_failed = any(sheet.get("status") == "failed" for sheet in sheets)

    ledger["all_printed"] = bool(all_printed)
    ledger["any_failed"] = bool(any_failed)
    if not all_printed or ledger.get("order_labeled"):
        return False

    ledger["failed_prints"] = []
    if confirm:
        try:
            client, sc, cfg = make_client()
            client.mark_order_printed(ledger["order_id"], sc.printed_at_key or None)
            if sc.printed_tag:
                client.add_order_tag(ledger["order_id"], sc.printed_tag)
            ledger["order_labeled"] = True
            ledger["labeled_at"] = _now_iso()
            ledger.pop("order_label_error", None)
        except Exception as exc:
            ledger["order_labeled"] = False
            ledger["order_label_error"] = str(exc)
            print(f"  shopify label warning: {exc}")
    else:
        ledger["order_labeled"] = False
    return True


def _update_ledger_from_rows(
    ledger: dict,
    rows: list[tuple[int, str]],
    *,
    cfg: dict,
    recent_log_lines: list[str],
    tesseract_path: str,
    notify_failures: bool,
    confirm_label: bool,
) -> tuple[dict, bool]:
    changed = False
    sheet_models = [Sheet(**sheet) for sheet in _normalize_sheet_dicts(ledger["sheets"])]
    before_state = {
        (sheet.url, sheet.index): (sheet.status, int(sheet.printed_count))
        for sheet in sheet_models
    }
    _update_runtime_sheet_statuses(sheet_models, rows)
    for model in sheet_models:
        if before_state.get((model.url, model.index)) != (model.status, int(model.printed_count)):
            changed = True
    ledger["sheets"] = [asdict(sheet) for sheet in sorted(sheet_models, key=_sheet_sort_key)]

    for sheet in ledger["sheets"]:
        if sheet.get("status") == "failed":
            current_fail_count = int(sheet.get("fail_count", 0) or 0)
            if not sheet.get("failure_reason"):
                sheet["failure_reason"] = queue_monitor.describe_failure_reason(
                    recent_log_lines,
                    tesseract_path=tesseract_path,
                )
                sheet["failed_at"] = _now_iso()
                sheet["fail_count"] = current_fail_count + 1
                changed = True
            elif current_fail_count <= 0:
                sheet["fail_count"] = 1
                changed = True
            if notify_failures and not sheet.get("failure_notified_at"):
                reason = sheet.get("failure_reason") or "Unknown error"
                retry_count = int(sheet.get("retry_count", 0) or 0)
                if retry_count >= MAX_AUTO_RETRIES:
                    if not sheet.get("retry_exhausted_notified_at"):
                        notify(
                            cfg,
                            f"{ledger['order_name']}: sheet[{sheet.get('index')}] failed after {retry_count} retries - {reason}",
                        )
                        sheet["retry_exhausted_notified_at"] = _now_iso()
                        changed = True
                else:
                    notify(
                        cfg,
                        f"{ledger['order_name']}: sheet[{sheet.get('index')}] failed - {reason}",
                    )
                    sheet["failure_notified_at"] = _now_iso()
                    changed = True
    if _record_supply_issue(
        ledger,
        cfg=cfg,
        recent_log_lines=recent_log_lines[-80:],
        tesseract_path=tesseract_path,
    ):
        changed = True
    if _refresh_failed_prints_summary(ledger):
        changed = True
    if _label_order_if_complete(ledger, confirm=confirm_label):
        changed = True
    return ledger, changed


# --------------------------------------------------------------------------- #
# reconcile against the live jobs table
# --------------------------------------------------------------------------- #
def _read_jobs_rows() -> list[tuple[int, str]]:
    """Return [(rowid, jobInfo_json)] currently in the jobs table."""
    conn = sqlite3.connect(str(inject.DB_PATH))
    try:
        cur = conn.execute("SELECT rowid, jobInfo FROM jobs")
        return cur.fetchall()
    finally:
        conn.close()


def classify_job(file_path: str, rows: list[tuple[int, str]]) -> str:
    """printed (row gone) | processing | pending | failed, keyed on filePath."""
    for _rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if info.get("filePath") == file_path:
            state = info.get("jobState")
            if state == 5:
                return "failed"
            if state == 2:
                return "processing"
            return "pending"
    # no row -> either completed(3) (deleted) or never inserted
    return "printed"


def _queue_has_live_work(rows: list[tuple[int, str]]) -> bool:
    counts = queue_monitor.count_job_states(rows)
    return counts.pending > 0 or counts.processing > 0 or counts.failed > 0


def _failed_file_paths(rows: list[tuple[int, str]]) -> set[str]:
    out: set[str] = set()
    for _rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if info.get("jobState") != 5:
            continue
        file_path = str(info.get("filePath") or "").strip()
        if file_path:
            out.add(file_path)
    return out


def _sheet_by_file_path(ledger: Optional[dict]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sheet in (ledger or {}).get("sheets", []):
        file_path = str(sheet.get("file_path") or "").strip()
        if file_path:
            out[file_path] = sheet
    return out


def retry_failed_rows(
    rows: list[tuple[int, str]],
    *,
    allowed_file_paths: Optional[set[str]] = None,
) -> RetryResult:
    updates: list[tuple[str, int]] = []
    for rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if info.get("jobState") != 5:
            continue
        file_path = str(info.get("filePath") or "").strip()
        if allowed_file_paths is not None and file_path not in allowed_file_paths:
            continue
        info["jobState"] = 1
        updates.append((json.dumps(info), int(rowid)))

    if not updates:
        return RetryResult(retried_rows=0, retried_files=[])

    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(str(inject.DB_PATH))
    try:
        for job_info, rowid in updates:
            conn.execute(
                "UPDATE jobs SET update_time = ?, jobInfo = ? WHERE rowid = ?",
                (now_ms, job_info, rowid),
            )
        conn.commit()
    finally:
        conn.close()

    retried_files: list[str] = []
    for job_info, _rowid in updates:
        try:
            info = json.loads(job_info)
        except (TypeError, json.JSONDecodeError):
            continue
        file_path = str(info.get("filePath") or "").strip()
        if file_path:
            retried_files.append(file_path)
    return RetryResult(retried_rows=len(updates), retried_files=retried_files)


def _clear_failure_state_for_retried_files(
    ledger: dict,
    retried_files: list[str],
) -> bool:
    if not retried_files:
        return False
    retried_set = set(retried_files)
    changed = False
    for sheet in ledger.get("sheets", []):
        if sheet.get("file_path") not in retried_set:
            continue
        if sheet.get("status") == "failed":
            sheet["status"] = "pending"
            changed = True
        sheet["retry_count"] = int(sheet.get("retry_count", 0) or 0) + 1
        changed = True
        for key in ("failure_reason", "failed_at", "failure_notified_at"):
            if sheet.get(key):
                sheet[key] = None
                changed = True
    return changed


def _maybe_retry_failed_rows(
    rows: list[tuple[int, str]],
    *,
    ledger: Optional[dict],
    alert_state: Optional[UntrackedQueueAlertState],
    cfg: dict,
    recent_log_lines: list[str],
    tesseract_path: str,
) -> tuple[list[tuple[int, str]], bool]:
    counts = queue_monitor.count_job_states(rows)
    if counts.failed <= 0:
        return rows, False

    supply_reason = queue_monitor.describe_supply_issue(
        recent_log_lines,
        tesseract_path=tesseract_path,
    )
    if supply_reason:
        return rows, False

    failure_reason = queue_monitor.describe_failure_reason(
        recent_log_lines,
        tesseract_path=tesseract_path,
    )
    sheet_by_path = _sheet_by_file_path(ledger)
    retry_counts = (alert_state.retry_counts if alert_state else None) or {}
    exhausted_failed_files = (alert_state.exhausted_failed_files if alert_state else None) or set()
    allowed_file_paths: set[str] = set()
    exhausted_now: list[str] = []
    exhausted_changed = False
    for file_path in _failed_file_paths(rows):
        if file_path in sheet_by_path:
            retry_count = int(sheet_by_path[file_path].get("retry_count", 0) or 0)
        else:
            retry_count = int(retry_counts.get(file_path, 0) or 0)
        if retry_count >= MAX_AUTO_RETRIES:
            exhausted_now.append(file_path)
        else:
            allowed_file_paths.add(file_path)

    order_label = ledger["order_name"] if ledger else "Printer queue"
    for file_path in exhausted_now:
        if ledger is not None:
            sheet = sheet_by_path.get(file_path)
            if sheet is None:
                continue
            if not sheet.get("retry_exhausted_notified_at"):
                notify(
                    cfg,
                    f"{order_label}: sheet[{sheet.get('index')}] failed after {MAX_AUTO_RETRIES} retries - {failure_reason}",
                )
                sheet["retry_exhausted_notified_at"] = _now_iso()
                sheet["failure_notified_at"] = sheet.get("failure_notified_at") or _now_iso()
                exhausted_changed = True
        elif file_path not in exhausted_failed_files:
            notify(
                cfg,
                f"{order_label}: {Path(file_path).name} failed after {MAX_AUTO_RETRIES} retries - {failure_reason}",
            )
            exhausted_failed_files.add(file_path)
            exhausted_changed = True

    result = retry_failed_rows(rows, allowed_file_paths=allowed_file_paths)
    if result.retried_rows <= 0:
        return rows, exhausted_changed

    notify(
        cfg,
        f"{order_label}: retrying {result.retried_rows} failed job(s) - {failure_reason}",
    )
    if ledger is not None:
        _clear_failure_state_for_retried_files(ledger, result.retried_files)
    elif alert_state is not None:
        for file_path in result.retried_files:
            alert_state.retry_counts[file_path] = int(alert_state.retry_counts.get(file_path, 0) or 0) + 1
    return _read_jobs_rows(), True


def _monitor_untracked_queue(
    rows: list[tuple[int, str]],
    *,
    cfg: dict,
    alert_state: UntrackedQueueAlertState,
    recent_log_lines: list[str],
    tesseract_path: str,
) -> None:
    supply_reason = queue_monitor.describe_supply_issue(
        recent_log_lines,
        tesseract_path=tesseract_path,
    )
    if supply_reason:
        if supply_reason != alert_state.active_supply_issue:
            notify(cfg, f"Printer issue: {supply_reason}")
            alert_state.active_supply_issue = supply_reason
    else:
        alert_state.active_supply_issue = None

    current_failed = _failed_file_paths(rows)
    new_failed = sorted(current_failed - (alert_state.active_failed_files or set()))
    for file_path in new_failed:
        reason = queue_monitor.describe_failure_reason(
            recent_log_lines,
            tesseract_path=tesseract_path,
        )
        notify(cfg, f"Printer queue failure: {Path(file_path).name} - {reason}")
    alert_state.active_failed_files = current_failed


def reconcile_order(order_name: str, *, confirm: bool = False) -> dict:
    """Update sheet statuses from the DB; label the order when fully printed."""
    ledger = load_ledger(order_name)
    if not ledger:
        raise SystemExit(f"No ledger for {order_name} (queue it first)")
    if not ledger.get("confirmed"):
        raise SystemExit(f"{order_name} was staged as a dry run; nothing was queued")

    rows = _read_jobs_rows()
    client, sc, cfg = make_client()
    tesseract_path = str((cfg.get("notifications") or {}).get("tesseract_path") or "")
    recent_log_lines = queue_monitor.read_recent_log_lines()
    rows, retried = _maybe_retry_failed_rows(
        rows,
        ledger=ledger,
        alert_state=None,
        cfg=cfg,
        recent_log_lines=recent_log_lines,
        tesseract_path=tesseract_path,
    )
    ledger, changed = _update_ledger_from_rows(
        ledger,
        rows,
        cfg=cfg,
        recent_log_lines=recent_log_lines,
        tesseract_path=tesseract_path,
        notify_failures=True,
        confirm_label=confirm,
    )
    changed = changed or retried
    assets = _parse_asset_rows(ledger.get("plan_assets"))
    if assets and (changed or ledger.get("shopify_sync_error") or not ledger.get("progress_status") or not ledger.get("plan_assets")):
        changed = _safe_sync_shopify_tracking(
            order={"id": ledger["order_id"]},
            assets=assets,
            ledger=ledger,
            client=client,
            sc=sc,
            context="reconcile",
        ) or changed

    if changed:
        _write_ledger(order_name, ledger)
    return ledger


def watch_order(
    order_name: str,
    *,
    confirm_label: bool,
    poll_seconds: float,
    idle_refresh_seconds: float,
    stop_check: Optional[Callable[[], None]] = None,
    prefetch_next: bool = False,
    prefetch_require_tags: Optional[list[str]] = None,
    prefetch_exclude_tags: Optional[list[str]] = None,
    prefetch_fulfillment_status: str = "",
    prefetch_limit: int = 0,
    prefetch_allowed: Optional[Callable[[], bool]] = None,
    prefetch_threads: Optional[list[threading.Thread]] = None,
) -> dict:
    ledger = load_ledger(order_name)
    if not ledger:
        raise SystemExit(f"No ledger for {order_name} (queue it first)")
    if not ledger.get("confirmed"):
        raise SystemExit(f"{order_name} was staged as a dry run; nothing was queued")

    cfg = load_config()
    client, sc, _cfg = make_client(cfg)
    tesseract_path = str((cfg.get("notifications") or {}).get("tesseract_path") or "")
    template_threshold = float(cfg.get("template_threshold", 0.88))
    click_pause = float(cfg.get("click_pause", 0.1))
    cursor = queue_monitor.LogCursor()
    cursor.prime()
    assets = _parse_asset_rows(ledger.get("plan_assets"))

    idle_since: float | None = None
    refresh_count = 0
    next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS
    prefetch_fired = False
    while True:
        if stop_check:
            stop_check()
        if time.time() >= next_maintenance_at:
            run_maintenance(cfg)
            next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS
        rows = _read_jobs_rows()
        cursor.read_new_lines()
        rows, retried = _maybe_retry_failed_rows(
            rows,
            ledger=ledger,
            alert_state=None,
            cfg=cfg,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
        )
        ledger, changed = _update_ledger_from_rows(
            ledger,
            rows,
            cfg=cfg,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
            notify_failures=True,
            confirm_label=confirm_label,
        )
        changed = changed or retried
        if assets and (changed or ledger.get("shopify_sync_error") or not ledger.get("progress_status") or not ledger.get("plan_assets")):
            changed = _safe_sync_shopify_tracking(
                order={"id": ledger["order_id"]},
                assets=assets,
                ledger=ledger,
                client=client,
                sc=sc,
                context=f"watch {order_name}",
            ) or changed
        if changed:
            _write_ledger(order_name, ledger)

        if _order_is_terminal(ledger):
            return ledger

        if prefetch_next and not prefetch_fired and (prefetch_allowed is None or prefetch_allowed()):
            # ledger["sheets"] are plain JSON dicts (not Sheet dataclass
            # instances), so compute this the dict-safe way rather than
            # calling _remaining_sheet_copies (which does attribute access).
            remaining_copies = sum(
                max(0, int(sheet.get("quantity", 1) or 1) - _sheet_printed_quantity(sheet))
                for sheet in ledger.get("sheets", [])
            )
            if remaining_copies <= 1:
                prefetch_fired = True
                prefetch_thread = threading.Thread(
                    target=_prefetch_next_order,
                    kwargs=dict(
                        active_order_id=ledger["order_id"],
                        require_tags=prefetch_require_tags or [],
                        exclude_tags=prefetch_exclude_tags or [],
                        fulfillment_status=prefetch_fulfillment_status,
                        limit=prefetch_limit,
                    ),
                    name="prefetch-next-order",
                    daemon=True,
                )
                if prefetch_threads is not None:
                    prefetch_threads.append(prefetch_thread)
                prefetch_thread.start()

        counts = queue_monitor.count_job_states(rows)
        printer_fail_state = queue_monitor.printer_is_in_fail_state(cursor.recent_lines())
        has_pending_work = any(
            sheet.get("status") in {"queued", "pending", "processing"}
            for sheet in ledger.get("sheets", [])
        )
        if printer_fail_state:
            idle_since = None
        elif has_pending_work and counts.processing == 0 and counts.pending > 0:
            if idle_since is None:
                idle_since = time.time()
            elif time.time() - idle_since >= idle_refresh_seconds:
                refresh_count += 1
                try:
                    result = queue_monitor.run_queue_refresh_click_flow(
                        threshold=template_threshold,
                        click_pause=click_pause,
                    )
                    status = "ok" if result.success else "incomplete"
                    detail = result.details or "no details"
                    actions = " -> ".join(result.actions) if result.actions else "no clicks"
                    print(f"  queue refresh[{refresh_count}] {status}: {actions} ({detail})")
                except Exception as exc:
                    print(f"  queue refresh[{refresh_count}] failed: {exc}")
                idle_since = time.time()
        else:
            idle_since = None

        if stop_check:
            stop_check()
        time.sleep(max(0.5, poll_seconds))


def watch_untracked_queue(
    *,
    poll_seconds: float,
    idle_refresh_seconds: float,
    stop_check: Optional[Callable[[], None]] = None,
) -> bool:
    cfg = load_config()
    tesseract_path = str((cfg.get("notifications") or {}).get("tesseract_path") or "")
    template_threshold = float(cfg.get("template_threshold", 0.88))
    click_pause = float(cfg.get("click_pause", 0.1))
    alert_state = UntrackedQueueAlertState()
    cursor = queue_monitor.LogCursor()
    cursor.prime()

    idle_since: float | None = None
    refresh_count = 0
    next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS
    while True:
        if stop_check:
            stop_check()
        if time.time() >= next_maintenance_at:
            run_maintenance(cfg)
            next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS

        rows = _read_jobs_rows()
        cursor.read_new_lines()
        if not rows:
            return True

        rows, _retried = _maybe_retry_failed_rows(
            rows,
            ledger=None,
            alert_state=alert_state,
            cfg=cfg,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
        )
        _monitor_untracked_queue(
            rows,
            cfg=cfg,
            alert_state=alert_state,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
        )

        if not _queue_has_live_work(rows):
            return True

        counts = queue_monitor.count_job_states(rows)
        failed_paths = _failed_file_paths(rows)
        if (
            counts.pending <= 0
            and counts.processing <= 0
            and failed_paths
            and failed_paths.issubset(alert_state.exhausted_failed_files or set())
        ):
            return False

        printer_fail_state = queue_monitor.printer_is_in_fail_state(cursor.recent_lines())
        if printer_fail_state:
            idle_since = None
        elif counts.processing == 0 and counts.pending > 0:
            if idle_since is None:
                idle_since = time.time()
            elif time.time() - idle_since >= idle_refresh_seconds:
                refresh_count += 1
                try:
                    result = queue_monitor.run_queue_refresh_click_flow(
                        threshold=template_threshold,
                        click_pause=click_pause,
                    )
                    status = "ok" if result.success else "incomplete"
                    detail = result.details or "no details"
                    actions = " -> ".join(result.actions) if result.actions else "no clicks"
                    print(f"  queue refresh[{refresh_count}] {status}: {actions} ({detail})")
                except Exception as exc:
                    print(f"  queue refresh[{refresh_count}] failed: {exc}")
                idle_since = time.time()
        else:
            idle_since = None

        if stop_check:
            stop_check()
        time.sleep(max(0.5, poll_seconds))


def _run_post_queue_click_flow(cfg: dict, *, label: str = "queue start") -> None:
    recent_log_lines = queue_monitor.read_recent_log_lines()
    if queue_monitor.printer_is_in_fail_state(recent_log_lines):
        print(f"  {label}: skipped click flow because printer is in a fail state")
        return
    try:
        result = queue_monitor.run_queue_refresh_click_flow(
            threshold=float(cfg.get("template_threshold", 0.88)),
            click_pause=float(cfg.get("click_pause", 0.1)),
        )
        status = "ok" if result.success else "incomplete"
        detail = result.details or "no details"
        actions = " -> ".join(result.actions) if result.actions else "no clicks"
        print(f"  {label}: {status}: {actions} ({detail})")
    except Exception as exc:
        print(f"  {label}: click flow failed: {exc}")


def _tracked_job_states(
    rows: list[tuple[int, str]],
    tracked_paths: set[str],
) -> dict[str, str]:
    states: dict[str, str] = {}
    for _rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            continue
        file_path = str(info.get("filePath") or "").strip()
        if not file_path or file_path not in tracked_paths:
            continue
        state = info.get("jobState")
        if state == 5:
            states[file_path] = "failed"
        elif state == 2:
            states[file_path] = "processing"
        else:
            states[file_path] = "pending"
    return states


def watch_timed_untracked_queue(
    order: dict,
    sheets: list[Sheet],
    *,
    started_at: float,
    poll_seconds: float,
    idle_refresh_seconds: float,
    stop_check: Optional[Callable[[], None]] = None,
) -> TimedPrintReport:
    cfg = load_config()
    tesseract_path = str((cfg.get("notifications") or {}).get("tesseract_path") or "")
    template_threshold = float(cfg.get("template_threshold", 0.88))
    click_pause = float(cfg.get("click_pause", 0.1))
    alert_state = UntrackedQueueAlertState()
    cursor = queue_monitor.LogCursor()
    cursor.prime()

    tracked_sheets = [sheet for sheet in sheets if sheet.file_path]
    tracked_paths = {str(sheet.file_path) for sheet in tracked_sheets if sheet.file_path}
    sheets_by_path = {str(sheet.file_path): sheet for sheet in tracked_sheets if sheet.file_path}
    ordered_paths = [str(sheet.file_path) for sheet in tracked_sheets if sheet.file_path]
    completed_paths: set[str] = set()
    laps: list[TimedLap] = []
    current_started_at = started_at

    idle_since: float | None = None
    refresh_count = 0
    next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS
    while True:
        if stop_check:
            stop_check()
        if time.time() >= next_maintenance_at:
            run_maintenance(cfg)
            next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS

        rows = _read_jobs_rows()
        cursor.read_new_lines()
        rows, _retried = _maybe_retry_failed_rows(
            rows,
            ledger=None,
            alert_state=alert_state,
            cfg=cfg,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
        )
        _monitor_untracked_queue(
            rows,
            cfg=cfg,
            alert_state=alert_state,
            recent_log_lines=cursor.recent_lines(),
            tesseract_path=tesseract_path,
        )

        states = _tracked_job_states(rows, tracked_paths)
        now = time.time()

        while True:
            next_path = next((path for path in ordered_paths if path not in completed_paths), None)
            if not next_path or next_path in states:
                break
            sheet = sheets_by_path[next_path]
            laps.append(
                TimedLap(
                    sheet_index=sheet.index,
                    file_path=next_path,
                    url=sheet.url,
                    copies=max(1, int(sheet.quantity)),
                    started_at=datetime.fromtimestamp(current_started_at, timezone.utc).isoformat(),
                    finished_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    duration_seconds=now - current_started_at,
                )
            )
            completed_paths.add(next_path)
            sheet.printed_count = max(sheet.printed_count, sheet.quantity)
            sheet.status = "printed"
            print(
                f"  lap[{len(laps)}] sheet[{sheet.index}] copies={sheet.quantity} "
                f"time={_format_duration(now - current_started_at)}"
            )
            current_started_at = now

        if len(completed_paths) >= len(tracked_paths):
            report = TimedPrintReport(
                order_id=str(order["id"]),
                order_name=str(order["name"]),
                started_at=datetime.fromtimestamp(started_at, timezone.utc).isoformat(),
                finished_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                laps=laps,
                total_jobs=len(tracked_sheets),
                total_copies=sum(max(1, int(sheet.quantity)) for sheet in tracked_sheets),
            )
            _save_timed_print_report(report)
            return report

        counts = queue_monitor.count_job_states(rows)
        failed_paths = _failed_file_paths(rows)
        if (
            counts.pending <= 0
            and counts.processing <= 0
            and failed_paths
            and failed_paths.issubset(alert_state.exhausted_failed_files or set())
        ):
            raise SystemExit("Timed print stopped with exhausted failed job(s)")

        printer_fail_state = queue_monitor.printer_is_in_fail_state(cursor.recent_lines())
        tracked_pending = sum(1 for path, status in states.items() if status == "pending")
        tracked_processing = sum(1 for path, status in states.items() if status == "processing")
        if printer_fail_state:
            idle_since = None
        elif tracked_processing == 0 and tracked_pending > 0:
            if idle_since is None:
                idle_since = time.time()
            elif time.time() - idle_since >= idle_refresh_seconds:
                refresh_count += 1
                try:
                    result = queue_monitor.run_queue_refresh_click_flow(
                        threshold=template_threshold,
                        click_pause=click_pause,
                    )
                    status = "ok" if result.success else "incomplete"
                    detail = result.details or "no details"
                    actions = " -> ".join(result.actions) if result.actions else "no clicks"
                    print(f"  queue refresh[{refresh_count}] {status}: {actions} ({detail})")
                except Exception as exc:
                    print(f"  queue refresh[{refresh_count}] failed: {exc}")
                idle_since = time.time()
        else:
            idle_since = None

        if stop_check:
            stop_check()
        time.sleep(max(0.5, poll_seconds))


def _sleep_until(
    deadline: float,
    *,
    stop_check: Optional[Callable[[], None]] = None,
    quantum: float = 0.5,
    wake_check: Optional[Callable[[], bool]] = None,
) -> None:
    while time.time() < deadline:
        if stop_check:
            stop_check()
        if wake_check and wake_check():
            return
        time.sleep(min(max(0.1, quantum), max(0.0, deadline - time.time())))


def _next_shopify_order_to_queue(
    client: ShopifyClient,
    sc,
    *,
    limit: int,
    require_tags: list[str],
    exclude_tags: list[str],
    fulfillment_status: str,
    exclude_order_ids: frozenset[str] = frozenset(),
) -> Optional[dict]:
    orders = client.list_orders_with_note_attributes(limit)
    orders.sort(key=lambda order: str(order.get("createdAt") or ""))

    required_tag_set = {_normalize_tag_value(tag) for tag in require_tags if tag.strip()}
    excluded_tag_set = {_normalize_tag_value(tag) for tag in exclude_tags if tag.strip()}
    desired_status = _normalize_fulfillment_status(fulfillment_status) if fulfillment_status else ""

    for order in orders:
        if order.get("id") in exclude_order_ids:
            continue
        if _remote_order_skip_reason(order, printed_tag=getattr(sc, "printed_tag", "")):
            continue
        tags = _normalize_tag_list(order.get("tags"))
        tag_set = {_normalize_tag_value(tag) for tag in tags}
        if required_tag_set and not required_tag_set.issubset(tag_set):
            continue
        if excluded_tag_set and tag_set.intersection(excluded_tag_set):
            continue
        if desired_status:
            actual_status = _normalize_fulfillment_status(order.get("displayFulfillmentStatus") or "")
            if actual_status != desired_status:
                continue

        order_state, assets, progress, printed_urls = fetch_order_state(client, sc, order["id"])
        if not assets:
            continue
        existing = load_ledger(order_state["name"])
        sheets = _merge_plan_with_existing(assets, existing, progress, printed_urls)
        _reindex_sheets(sheets)
        pending = [sheet for sheet in sheets if not _sheet_is_printed(sheet)]
        if pending:
            return order_state
    return None


@dataclass
class QueueOrderResult:
    order: dict
    ledger: dict
    queued_count: int
    queued_copies: int


def _queue_order_core(
    order_ref: str,
    *,
    limit: int = 0,
    asset_index: Optional[int] = None,
    match: str = "",
    confirm: bool,
    wipe_queue: bool = True,
    run_click_flow: bool = True,
    quiet: bool = False,
) -> QueueOrderResult:
    """Fetch, prepare, and (optionally) insert live rows for one order.

    ``wipe_queue=False`` skips ``clear_live_queue()`` so this can append rows
    behind whatever another order already has in flight -- used for
    pre-staging the next order while the current one is still printing.
    """

    def _p(msg: str) -> None:
        if not quiet:
            print(msg)

    client, sc, cfg = make_client()
    cut_calibration = _cut_calibration_rows(cfg) if confirm else None
    order, assets, progress, printed_urls = fetch_order_state(client, sc, order_ref)
    if not assets:
        raise SystemExit(f"No generated sheets for {order['name']}")
    assets = _select_assets(assets, limit=limit, asset_index=asset_index, match=match)
    existing = load_ledger(order["name"])
    sheets = _merge_plan_with_existing(assets, existing, progress, printed_urls)
    _reindex_sheets(sheets)

    queue_clear_result: QueueClearResult | None = None
    if confirm:
        if wipe_queue:
            queue_clear_result = clear_live_queue()
            for sheet in sheets:
                _reset_sheet_for_requeue(sheet)
    else:
        rows = _read_jobs_rows()
        _update_runtime_sheet_statuses(sheets, rows)

    workdir = LEDGER_DIR / f"{order['name'].replace('#','')}_prep"
    for sheet in sheets:
        if sheet.status == "prepared":
            ensure_sheet_prepared(sheet, workdir)

    pending_candidates = [
        sheet for sheet in sheets if sheet.status in {"prepared", "pending", "queued", "processing"}
    ]
    queued_now = [sheet for sheet in sheets if sheet.status == "prepared"]
    total_copies = _sheet_total_quantity(sheets)
    printed_copies = sum(min(s.quantity, s.printed_count) for s in sheets)
    active_copies = sum(
        max(0, s.quantity - s.printed_count)
        for s in pending_candidates
    ) - sum(max(0, s.quantity - s.printed_count) for s in queued_now)
    to_queue_copies = sum(max(0, s.quantity - s.printed_count) for s in queued_now)
    _p(
        f"{order['name']}: plan={len(sheets)} job(s) / {total_copies} copy(s), "
        f"already-printed={printed_copies}, "
        f"active={active_copies}, to-queue={to_queue_copies}"
    )

    if not confirm:
        if not quiet:
            _print_sheet_summary(sheets)
        save_ledger(order, sheets, confirm=False, assets=assets, existing=existing)
        _p("\nDRY RUN -- pass --confirm to stage + insert pending(1) rows and print.")
        return QueueOrderResult(order=order, ledger=load_ledger(order["name"]) or {}, queued_count=0, queued_copies=0)

    if queue_clear_result:
        _p(
            f"  cleared live queue: rows={queue_clear_result.removed_rows} "
            f"jobdirs={queue_clear_result.removed_dirs}"
        )

    queued_count = 0
    queued_copies = 0
    for s in sheets:
        if s.status != "prepared":
            continue
        queue_sheet(s, confirm=True, cut_calibration=cut_calibration)
        queued_count += 1
        queued_copies += max(0, s.quantity - s.printed_count)
        _p(f"  queued sheet[{s.index}] qty={s.quantity} job_id={s.job_id} row={s.db_row_id}")
    path = save_ledger(order, sheets, confirm=True, assets=assets, existing=existing)
    ledger = load_ledger(order["name"]) or {}
    _label_order_if_complete(ledger, confirm=True)
    _safe_sync_shopify_tracking(
        order,
        assets,
        ledger,
        client=client,
        sc=sc,
        context=f"queue {order['name']}",
    )
    _write_ledger(order["name"], ledger)
    active_count = sum(
        max(0, s.quantity - s.printed_count)
        for s in sheets
        if s.status in {"pending", "queued", "processing"}
    )
    _p(
        f"\nQueued {queued_count} new job(s) / {queued_copies} copy(s), active now={active_count}. Ledger -> {path}"
    )
    if queued_count > 0 and run_click_flow:
        _run_post_queue_click_flow(cfg, label="post-queue refresh")
    return QueueOrderResult(order=order, ledger=ledger, queued_count=queued_count, queued_copies=queued_copies)


def _queue_order_for_daemon(
    order_ref: str,
    *,
    poll_seconds: float,
    idle_refresh_seconds: float,
) -> None:
    _queue_order_core(order_ref, confirm=True, wipe_queue=True)


_PREFETCH_LOCK = threading.Lock()
_PREFETCH_IN_FLIGHT: set[str] = set()


def _prefetch_next_order(
    *,
    active_order_id: str,
    require_tags: list[str],
    exclude_tags: list[str],
    fulfillment_status: str,
    limit: int,
) -> None:
    """Stage + queue the next eligible Shopify order behind whatever is
    already printing, without touching the live queue's existing rows.

    Runs in a background thread from ``watch_order`` once the active order
    is down to its last copy. Best-effort: any failure here just means we
    fall back to the normal post-order fetch, so nothing here may raise.
    """
    try:
        client, sc, cfg = make_client()
        exclude_ids = {active_order_id}
        exclude_ids.update(ledger["order_id"] for ledger in _active_confirmed_ledgers())
        order = _next_shopify_order_to_queue(
            client,
            sc,
            limit=limit,
            require_tags=require_tags,
            exclude_tags=exclude_tags,
            fulfillment_status=fulfillment_status,
            exclude_order_ids=frozenset(exclude_ids),
        )
        if not order:
            return
        with _PREFETCH_LOCK:
            if order["id"] in _PREFETCH_IN_FLIGHT:
                return
            _PREFETCH_IN_FLIGHT.add(order["id"])
        try:
            print(f"  prefetch: staging {order['name']} behind the active order")
            result = _queue_order_core(
                order["id"],
                confirm=True,
                wipe_queue=False,
                run_click_flow=False,
            )
            print(
                f"  prefetch: {result.order['name']} staged, "
                f"{result.queued_count} job(s)/{result.queued_copies} copy(s) queued"
            )
        finally:
            with _PREFETCH_LOCK:
                _PREFETCH_IN_FLIGHT.discard(order["id"])
    except Exception as exc:
        print(f"  prefetch: skipped due to error: {exc}")


def _announce_daemon_status(message: str) -> None:
    print(message, flush=True)
    try:
        if not (load_config().get("notifications") or {}).get("speech_enabled", True):
            return
        subprocess.run(
            ["/usr/bin/say", message],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _report_supply_warnings(cfg: dict, warnings: list[str]) -> None:
    for message in warnings:
        _announce_daemon_status(message)
        notify(cfg, message)


def cmd_supplies(args) -> int:
    cfg = load_config()
    usage, warnings = supply_tracking.SupplyTracker().update(refilled=args.refilled)
    _report_supply_warnings(cfg, warnings)
    if usage.position is None:
        print("Supply cycle: waiting for a finished sheet or a supply reset.")
    else:
        print(
            f"Supply cycle: {usage.position} of {supply_tracking.INK_WARNING} sheets complete. "
            f"Next sheet: {usage.position + 1}."
        )
    return 0


def cmd_daemon(args) -> int:
    cfg = load_config()
    client, sc, cfg = make_client(cfg)
    shopify_cfg = cfg.get("shopify") or {}
    printed_tag = (sc.printed_tag or "").strip()
    require_tags = _normalize_tag_list(shopify_cfg.get("required_tags"))
    exclude_tags = _normalize_tag_list(args.exclude_tag or [])
    if printed_tag:
        exclude_tags.append(printed_tag)
    require_tags.extend(_normalize_tag_list(args.require_tag or []))
    fulfillment_status = str(args.fulfillment_status or "").strip()
    tesseract_path = str((cfg.get("notifications") or {}).get("tesseract_path") or "")
    alert_state = UntrackedQueueAlertState()
    stop_monitor = HoldQStopMonitor(hold_seconds=args.q_hold_seconds)
    stop_monitor.start()
    next_maintenance_at = time.time()
    batch_orders: dict[str, bool] = {}
    draining = False
    prefetch_threads: list[threading.Thread] = []
    completion_pending: set[str] = set()
    failed_orders: set[str] = set()
    queue_failed = False
    supply_tracker = supply_tracking.SupplyTracker()
    next_supply_poll = 0.0

    def check_daemon() -> None:
        nonlocal next_supply_poll
        stop_monitor.raise_if_stopped()
        now = time.monotonic()
        if now < next_supply_poll:
            return
        next_supply_poll = now + 2.0
        try:
            _, warnings = supply_tracker.update()
        except (OSError, sqlite3.Error) as exc:
            print(f"Supply tracking error: {exc}", flush=True)
            next_supply_poll = now + 30.0
            return
        _report_supply_warnings(cfg, warnings)

    def request_shutdown(_signum, _frame) -> None:
        nonlocal draining
        if draining:
            raise KeyboardInterrupt
        draining = True
        print("\nFinishing queued orders and any in-progress prefetch, then exiting. "
              "Press Ctrl+C again to interrupt immediately.", flush=True)

    print("Ctrl+C once: finish queued orders and exit. Ctrl+C again: interrupt immediately.", flush=True)
    if stop_monitor.enabled:
        print(f"Daemon running. Hold Q for {args.q_hold_seconds:.1f}s to stop immediately.")
    else:
        print("Daemon running. Q hold stop is unavailable because pynput could not be loaded.")

    previous_sigint = signal.signal(signal.SIGINT, request_shutdown)
    try:
        while True:
            try:
                check_daemon()
                prefetch_threads[:] = [thread for thread in prefetch_threads if thread.is_alive()]
                # A prefetch can still be searching, before it creates a ledger or live row.
                if draining and prefetch_threads:
                    _sleep_until(time.time() + 0.5, stop_check=check_daemon)
                    continue
                if time.time() >= next_maintenance_at:
                    run_maintenance(cfg)
                    next_maintenance_at = time.time() + MAINTENANCE_INTERVAL_SECONDS

                active_ledgers = _active_confirmed_ledgers()
                if active_ledgers:
                    active = active_ledgers[0]
                    skip_reason = _maybe_disable_stale_active_ledger(active, client=client, sc=sc)
                    if skip_reason:
                        print(f"Ignoring stale active order {active['order_name']}: {skip_reason}")
                        continue
                    rows = _read_jobs_rows()
                    if not _queue_has_live_work(rows) and not draining:
                        if prefetch_threads:
                            _sleep_until(time.time() + 0.5, stop_check=check_daemon)
                            continue
                        print(f"Resuming {active['order_name']} ({active['order_id']})")
                        _queue_order_for_daemon(
                            active["order_id"],
                            poll_seconds=args.poll_seconds,
                            idle_refresh_seconds=args.idle_refresh_seconds,
                        )
                    print(f"Watching active order {active['order_name']}")
                    finished = watch_order(
                        active["order_name"],
                        confirm_label=True,
                        poll_seconds=args.poll_seconds,
                        idle_refresh_seconds=args.idle_refresh_seconds,
                        stop_check=check_daemon,
                        prefetch_next=not args.no_prefetch,
                        prefetch_require_tags=require_tags,
                        prefetch_exclude_tags=exclude_tags,
                        prefetch_fulfillment_status=fulfillment_status,
                        prefetch_limit=args.limit,
                        prefetch_allowed=lambda: not draining,
                        prefetch_threads=prefetch_threads,
                    )
                    order_id = active["order_id"]
                    all_printed = bool(finished.get("all_printed"))
                    if all_printed and not batch_orders.get(order_id):
                        _announce_daemon_status(f"Completed order {active['order_name']}.")
                    batch_orders[order_id] = all_printed
                    if all_printed:
                        failed_orders.discard(active["order_name"])
                        if not finished.get("order_labeled") or finished.get("shopify_sync_error"):
                            completion_pending.add(active["order_name"])
                        else:
                            completion_pending.discard(active["order_name"])
                    else:
                        failed_orders.add(active["order_name"])
                    continue

                rows = _read_jobs_rows()
                if _queue_has_live_work(rows) and not (draining and queue_failed):
                    if draining:
                        queue_failed = not watch_untracked_queue(
                            poll_seconds=args.poll_seconds,
                            idle_refresh_seconds=args.idle_refresh_seconds,
                            stop_check=check_daemon,
                        )
                        continue
                    recent_log_lines = queue_monitor.read_recent_log_lines()
                    rows, _retried = _maybe_retry_failed_rows(
                        rows,
                        ledger=None,
                        alert_state=alert_state,
                        cfg=cfg,
                        recent_log_lines=recent_log_lines,
                        tesseract_path=tesseract_path,
                    )
                    _monitor_untracked_queue(
                        rows,
                        cfg=cfg,
                        alert_state=alert_state,
                        recent_log_lines=recent_log_lines,
                        tesseract_path=tesseract_path,
                    )
                    _sleep_until(
                        time.time() + max(5.0, args.poll_seconds),
                        stop_check=check_daemon,
                    )
                    continue

                if prefetch_threads:
                    _sleep_until(time.time() + 0.5, stop_check=check_daemon)
                    continue

                if draining:
                    for order_name in list(completion_pending):
                        finished = reconcile_order(order_name, confirm=True)
                        if finished.get("all_printed") and finished.get("order_labeled") and not finished.get("shopify_sync_error"):
                            completion_pending.discard(order_name)
                    if completion_pending:
                        print("Waiting for Shopify completion updates: " + ", ".join(sorted(completion_pending)), flush=True)
                        _sleep_until(time.time() + max(5.0, args.poll_seconds), stop_check=check_daemon)
                        continue
                    if queue_failed or failed_orders:
                        print("Stopped after queued work. Some sheets failed; saved progress is retained.", flush=True)
                        return 1
                    print("Finished queued orders; progress saved and Shopify updated. Safe to shut down.", flush=True)
                    return 0

                order = _next_shopify_order_to_queue(
                    client,
                    sc,
                    limit=args.limit,
                    require_tags=require_tags,
                    exclude_tags=exclude_tags,
                    fulfillment_status=fulfillment_status,
                )
                if order and not draining:
                    print(f"Queueing {order['name']} from Shopify")
                    _queue_order_for_daemon(
                        order["id"],
                        poll_seconds=args.poll_seconds,
                        idle_refresh_seconds=args.idle_refresh_seconds,
                    )
                    continue

                if batch_orders:
                    # Prefetch may have queued a sheet while Shopify was queried.
                    with _PREFETCH_LOCK:
                        prefetch_running = bool(_PREFETCH_IN_FLIGHT)
                    if (
                        not prefetch_running
                        and not _active_confirmed_ledgers()
                        and not _queue_has_live_work(_read_jobs_rows())
                    ):
                        if all(batch_orders.values()):
                            _announce_daemon_status("Completed batch. Watching for more orders.")
                        batch_orders.clear()

                _sleep_until(
                    time.time() + max(10.0, float(args.interval)),
                    stop_check=check_daemon,
                    wake_check=lambda: draining,
                )
            except DaemonStopRequested:
                raise
            except ShopifyError as exc:
                label = "transient Shopify error" if _is_transient_shopify_error(exc) else "Shopify error"
                print(f"Daemon {label}: {exc}")
                _sleep_until(
                    time.time() + max(15.0, args.poll_seconds * 3.0),
                    stop_check=check_daemon,
                )
            except Exception as exc:
                print(f"Daemon loop error: {exc}")
                notify(cfg, f"Auto printer daemon error: {exc}")
                _sleep_until(
                    time.time() + max(15.0, args.poll_seconds * 3.0),
                    stop_check=check_daemon,
                )
    except DaemonStopRequested:
        print("Daemon stopped by Q hold.")
        return 0
    except KeyboardInterrupt:
        print("Interrupted immediately. Queued sheets may still print; completion tracking has stopped.", flush=True)
        return 130
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        stop_monitor.stop()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_sheet_summary(sheets: list[Sheet]) -> None:
    for s in sheets:
        b = s.cut_bounds
        bounds = f"x[{b[0]}..{b[1]}] y[{b[2]}..{b[3]}]" if b else "n/a"
        print(
            f"  [{s.index}] cut_points={s.cut_points} cut={bounds} qty={s.quantity} printed={s.printed_count}/{s.quantity}\n"
            f"       jpg={s.jpg}\n"
            f"       url={s.url}"
        )


def _print_asset_progress_summary(ledger: dict) -> None:
    assets = _parse_asset_rows(ledger.get("plan_assets"))
    if not assets:
        return
    sheets = [Sheet(**sheet) if isinstance(sheet, dict) else sheet for sheet in ledger.get("sheets", [])]
    progress_assets = _progress_assets_from_sheets(assets, sheets)
    if not progress_assets:
        return
    print("\nAsset progress:")
    for asset in progress_assets:
        print(
            f"  {asset.printed}/{asset.quantity} {asset.status}  {asset.url}"
        )


def cmd_pull(args) -> int:
    client, sc, cfg = make_client()
    order, assets, progress, printed_urls = fetch_order_state(client, sc, args.order)
    print(f"{order['name']}\t{order['id']}\t{order.get('createdAt')}")
    print(f"assets: {len(assets)}")
    if not assets:
        print("  (no generated sheets found)")
        return 0
    assets = _select_assets(
        assets,
        limit=args.limit,
        asset_index=getattr(args, "asset_index", None),
        match=getattr(args, "match", ""),
    )
    existing = load_ledger(order["name"])
    sheets = _merge_plan_with_existing(assets, existing, progress, printed_urls)
    _reindex_sheets(sheets)
    pending_sheets = [sheet for sheet in sheets if not _sheet_is_printed(sheet)]
    workdir = LEDGER_DIR / f"{order['name'].replace('#','')}_prep"
    for sheet in pending_sheets:
        ensure_sheet_prepared(sheet, workdir)
    if not pending_sheets:
        print("  (all sheets already tracked as printed)")
    else:
        _print_sheet_summary(pending_sheets)
    print(
        f"\nPrepared {len(pending_sheets)} pending job(s) / {_sheet_total_quantity(pending_sheets)} copy(s) under {workdir}"
    )
    print("(read-only: nothing queued, nothing written to Shopify)")
    save_ledger(order, sheets, confirm=False, assets=assets, existing=existing)
    return 0


def cmd_queue(args) -> int:
    result = _queue_order_core(
        args.order,
        limit=args.limit,
        asset_index=getattr(args, "asset_index", None),
        match=getattr(args, "match", ""),
        confirm=args.confirm,
        wipe_queue=True,
    )

    if not args.confirm:
        return 0

    if args.no_watch:
        print(
            "Watch disabled; run `watch --order %s --confirm` to monitor and auto-start."
            % result.order["name"]
        )
        return 0

    print(
        "Watching the queue now: if nothing is printing for %.0fs, the queue refresh click flow will run."
        % args.idle_refresh_seconds
    )
    final_ledger = watch_order(
        result.order["name"],
        confirm_label=True,
        poll_seconds=args.poll_seconds,
        idle_refresh_seconds=args.idle_refresh_seconds,
    )
    printed, failed = _sheet_counts(final_ledger)
    print(
        f"{final_ledger['order_name']}: printed={printed}/{_sheet_total_quantity(final_ledger['sheets'])} "
        f"failed={failed} labeled={final_ledger.get('order_labeled')}"
    )
    return 0


def cmd_print_order(args) -> int:
    client, sc, cfg = make_client()
    cut_calibration = _cut_calibration_rows(cfg) if args.confirm else None
    order, assets = fetch_order(client, sc, args.order)
    if not assets:
        raise SystemExit(f"No generated sheets for {order['name']}")
    assets = _select_assets(
        assets,
        limit=args.limit,
        asset_index=getattr(args, "asset_index", None),
        match=getattr(args, "match", ""),
    )
    assets = _apply_copies_override(assets, copies=getattr(args, "copies", None))

    sheets = _build_plan_sheets(assets)
    _reindex_sheets(sheets)

    total_copies = _sheet_total_quantity(sheets)
    print(f"{order['name']}: direct print {len(sheets)} job(s) / {total_copies} copy(s)")

    queue_clear_result: QueueClearResult | None = None
    if args.confirm:
        queue_clear_result = clear_live_queue()

    with tempfile.TemporaryDirectory(prefix=f"{order['name'].replace('#', '')}_print_") as tmp:
        workdir = Path(tmp)
        for sheet in sheets:
            ensure_sheet_prepared(sheet, workdir)

        if not args.confirm:
            _print_sheet_summary(sheets)
            print("\nDRY RUN -- pass --confirm to clear the live queue and print this order only.")
            return 0

        print(
            f"  cleared live queue: rows={queue_clear_result.removed_rows} "
            f"jobdirs={queue_clear_result.removed_dirs}"
        )

        queued_jobs = 0
        queued_copies = 0
        for sheet in sheets:
            queue_sheet(sheet, confirm=True, cut_calibration=cut_calibration)
            queued_jobs += 1
            queued_copies += max(0, int(sheet.quantity) - int(sheet.printed_count))
            print(
                f"  queued sheet[{sheet.index}] qty={sheet.quantity} "
                f"job_id={sheet.job_id} row={sheet.db_row_id}"
            )

    print(f"\nQueued {queued_jobs} job(s) / {queued_copies} copy(s) for {order['name']}.")
    if queued_jobs > 0:
        _run_post_queue_click_flow(cfg, label="post-queue refresh")
    if args.no_watch:
        print("Watch disabled; the command exits after queueing.")
        return 0

    print(
        "Watching the live queue only: no Shopify progress/tags will be updated, "
        "but failures and printer issues will still notify."
    )
    success = watch_untracked_queue(
        poll_seconds=args.poll_seconds,
        idle_refresh_seconds=args.idle_refresh_seconds,
    )
    if success:
        print("Live queue drained.")
        return 0
    print("Live queue stopped with exhausted failed job(s).")
    return 1


def cmd_time_order(args) -> int:
    client, sc, cfg = make_client()
    cut_calibration = _cut_calibration_rows(cfg) if args.confirm else None
    order, assets = fetch_order(client, sc, args.order)
    if not assets:
        raise SystemExit(f"No generated sheets for {order['name']}")
    assets = _select_assets(
        assets,
        limit=args.limit,
        asset_index=getattr(args, "asset_index", None),
        match=getattr(args, "match", ""),
    )
    assets = _apply_copies_override(assets, copies=getattr(args, "copies", None))

    sheets = _build_plan_sheets(assets)
    _reindex_sheets(sheets)
    total_copies = _sheet_total_quantity(sheets)
    print(f"{order['name']}: timed print {len(sheets)} job(s) / {total_copies} copy(s)")

    queue_clear_result: QueueClearResult | None = None
    if args.confirm:
        queue_clear_result = clear_live_queue()

    with tempfile.TemporaryDirectory(prefix=f"{order['name'].replace('#', '')}_time_") as tmp:
        workdir = Path(tmp)
        for sheet in sheets:
            ensure_sheet_prepared(sheet, workdir)

        if not args.confirm:
            _print_sheet_summary(sheets)
            print("\nDRY RUN -- pass --confirm to clear the live queue, print, and time this order.")
            return 0

        print(
            f"  cleared live queue: rows={queue_clear_result.removed_rows} "
            f"jobdirs={queue_clear_result.removed_dirs}"
        )

        for sheet in sheets:
            queue_sheet(sheet, confirm=True, cut_calibration=cut_calibration)
            print(
                f"  queued sheet[{sheet.index}] qty={sheet.quantity} "
                f"job_id={sheet.job_id} row={sheet.db_row_id}"
            )

        print("Starting timed watch after post-queue click flow...")
        _run_post_queue_click_flow(cfg, label="post-queue refresh")
        report = watch_timed_untracked_queue(
            order,
            sheets,
            started_at=time.time(),
            poll_seconds=args.poll_seconds,
            idle_refresh_seconds=args.idle_refresh_seconds,
        )

    print(f"\nTimed print finished for {report.order_name}")
    for lap in report.laps:
        print(
            f"  sheet[{lap.sheet_index}] copies={lap.copies} "
            f"time={_format_duration(lap.duration_seconds)}"
        )
    print(
        f"Total: {_format_duration(report.total_seconds)}  "
        f"Avg/job: {_format_duration(report.average_job_seconds)}  "
        f"Avg/copy: {_format_duration(report.average_copy_seconds)}"
    )
    if report.report_path:
        print(f"Report -> {report.report_path}")
    return 0


def cmd_estimate_unfulfilled_time(args) -> int:
    cfg = load_config()
    client, sc, cfg = make_client(cfg)
    shopify_cfg = cfg.get("shopify") or {}
    printed_tag = (sc.printed_tag or "").strip()
    require_tags = _normalize_tag_list(shopify_cfg.get("required_tags"))
    exclude_tags = _normalize_tag_list(args.exclude_tag or [])
    if printed_tag:
        exclude_tags.append(printed_tag)
    require_tags.extend(_normalize_tag_list(args.require_tag or []))

    estimate = estimate_unfulfilled_prints(
        client,
        sc,
        limit=args.limit,
        require_tags=require_tags,
        exclude_tags=exclude_tags,
        fulfillment_status=args.fulfillment_status,
        sheet_seconds=args.sheet_seconds,
        refill_every_sheets=args.refill_every_sheets,
        refill_seconds=args.refill_seconds,
    )

    print(f"Generated: {estimate.generated_at_local}")
    print(
        f"Pending orders={len(estimate.orders)} "
        f"jobs={estimate.total_jobs} sheets={estimate.total_sheets}"
    )
    print(
        f"Base print time: {_format_duration(estimate.print_seconds)} "
        f"({_format_duration(estimate.sheet_seconds)} per sheet)"
    )
    print(
        f"Refill buffer: {estimate.refill_stops} stop(s) every "
        f"{estimate.refill_every_sheets} sheets -> {_format_duration(estimate.refill_total_seconds)}"
    )
    print(f"Estimated total: {_format_duration(estimate.total_seconds)}")
    print(f"Estimated completion (America/Los_Angeles): {estimate.completion_at_local}")

    if args.show_orders and estimate.orders:
        print("\nPer-order remaining sheets:")
        for row in estimate.orders:
            print(
                f"  {row.order_name}: {row.remaining_sheets} sheet(s) "
                f"across {row.remaining_jobs} job(s)"
            )

    if estimate.skipped_orders:
        print(f"\nSkipped {len(estimate.skipped_orders)} order(s) due to transient Shopify errors.")
        if args.show_skipped:
            for row in estimate.skipped_orders:
                print(f"  {row['order_name'] or row['order_id']}: {row['error']}")
    return 0


def cmd_clear_order(args) -> int:
    order_name = str(args.order or "").strip()
    if not order_name:
        raise SystemExit("Order is required")
    if not order_name.startswith("#"):
        order_name = f"#{order_name}"

    summary = clear_order_local_state(order_name, confirm=bool(args.confirm))
    print(f"{order_name}: local reset")
    print(f"  ledger={summary['ledger_path']}")
    print(f"  prep_dir={summary['prep_dir']}")

    if not args.confirm:
        print("\nDRY RUN -- pass --confirm to clear the live queue and delete this order's local state.")
        return 0

    print(
        f"  cleared live queue: rows={summary['queue_rows_removed']} "
        f"jobdirs={summary['queue_dirs_removed']}"
    )
    print(
        f"  removed local state: ledger={summary['ledger_removed']} "
        f"prep={summary['prep_removed']}"
    )
    return 0


def cmd_status(args) -> int:
    rows = _read_jobs_rows()
    if not rows:
        print("jobs table empty (nothing pending/processing/failed).")
        return 0
    print(f"{len(rows)} row(s) in jobs table:")
    for rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            print(f"  rowid={rowid} <unparseable>")
            continue
        state = info.get("jobState")
        label = {1: "pending", 2: "processing", 3: "completed", 5: "FAILED"}.get(state, str(state))
        print(f"  rowid={rowid} state={state}({label}) file={info.get('filePath')}")
    return 0


def cmd_reconcile(args) -> int:
    ledger = reconcile_order(args.order, confirm=args.confirm)
    printed, failed = _sheet_counts(ledger)
    print(f"{ledger['order_name']}: "
          f"printed={printed}/"
          f"{_sheet_total_quantity(ledger['sheets'])} "
          f"failed={failed} labeled={ledger.get('order_labeled')}")
    for s in ledger["sheets"]:
        extra = f" reason={s.get('failure_reason')}" if s.get("failure_reason") else ""
        print(
            f"  [{s['index']}] {s['status']} printed={s.get('printed_count', 0)}/{s.get('quantity', 1)} "
            f"job_id={s.get('job_id')}{extra}"
        )
    _print_asset_progress_summary(ledger)
    if ledger.get("failed_prints"):
        print("\nFailed prints:")
        for row in ledger["failed_prints"]:
            print(
                f"  [{row.get('index')}] status={row.get('status')} "
                f"printed={row.get('printed_count', 0)}/{row.get('quantity', 1)} "
                f"fails={row.get('fail_count')} retries={row.get('retry_count')} "
                f"reason={row.get('failure_reason') or 'n/a'}"
            )
    if ledger.get("all_printed") and not args.confirm and not ledger.get("order_labeled"):
        print("\nAll sheets printed -- pass --confirm to tag the order 'Stickers Printed'.")
    return 0


def cmd_watch(args) -> int:
    ledger = watch_order(
        args.order,
        confirm_label=args.confirm,
        poll_seconds=args.poll_seconds,
        idle_refresh_seconds=args.idle_refresh_seconds,
    )
    printed, failed = _sheet_counts(ledger)
    print(
        f"{ledger['order_name']}: printed={printed}/{_sheet_total_quantity(ledger['sheets'])} "
        f"failed={failed} labeled={ledger.get('order_labeled')}"
    )
    for s in ledger["sheets"]:
        extra = f" reason={s.get('failure_reason')}" if s.get("failure_reason") else ""
        print(
            f"  [{s['index']}] {s['status']} printed={s.get('printed_count', 0)}/{s.get('quantity', 1)} "
            f"job_id={s.get('job_id')}{extra}"
        )
    return 0


def cmd_test_click_flow(args) -> int:
    result = queue_monitor.run_queue_refresh_click_flow(
        threshold=args.threshold,
        click_pause=args.click_pause,
        step_delay=args.step_delay,
    )
    status = "success" if result.success else "incomplete"
    actions = " -> ".join(result.actions) if result.actions else "no clicks"
    print(f"click flow {status}: {actions}")
    if result.details:
        print(result.details)
    return 0 if result.success else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    p_pull = sub.add_parser("pull", help="fetch + prepare an order's sheets (read-only)")
    p_pull.add_argument("--order", required=True)
    p_pull.add_argument("--limit", type=int, default=0, help="only first N sheets")
    p_pull.add_argument("--asset-index", type=int, default=None, help="only one asset by 0-based index")
    p_pull.add_argument("--match", default="", help="only assets whose URL contains this text")
    p_pull.set_defaults(func=cmd_pull)

    p_queue = sub.add_parser("queue", help="prepare + stage + queue an order (needs --confirm to print)")
    p_queue.add_argument("--order", required=True)
    p_queue.add_argument("--limit", type=int, default=0)
    p_queue.add_argument("--asset-index", type=int, default=None, help="only one asset by 0-based index")
    p_queue.add_argument("--match", default="", help="only assets whose URL contains this text")
    p_queue.add_argument("--confirm", action="store_true", help="actually insert pending(1) rows")
    p_queue.add_argument(
        "--no-watch",
        action="store_true",
        help="queue and exit without monitoring / queue-refresh automation",
    )
    p_queue.add_argument("--poll-seconds", type=float, default=2.0)
    p_queue.add_argument("--idle-refresh-seconds", type=float, default=30.0)
    p_queue.set_defaults(func=cmd_queue)

    p_print = sub.add_parser(
        "print-order",
        help="print one order directly without Shopify progress/tag updates",
    )
    p_print.add_argument("--order", required=True)
    p_print.add_argument("--limit", type=int, default=0)
    p_print.add_argument("--asset-index", type=int, default=None, help="only one asset by 0-based index")
    p_print.add_argument("--match", default="", help="only assets whose URL contains this text")
    p_print.add_argument("--copies", type=int, default=None, help="override the selected asset to print exactly this many copies")
    p_print.add_argument("--confirm", action="store_true", help="actually clear the queue and insert print rows")
    p_print.add_argument(
        "--no-watch",
        action="store_true",
        help="queue and exit without monitoring / queue-refresh automation",
    )
    p_print.add_argument("--poll-seconds", type=float, default=2.0)
    p_print.add_argument("--idle-refresh-seconds", type=float, default=30.0)
    p_print.set_defaults(func=cmd_print_order)

    p_time = sub.add_parser(
        "time-order",
        help="print one order directly and record per-sheet queue timing laps",
    )
    p_time.add_argument("--order", required=True)
    p_time.add_argument("--limit", type=int, default=0)
    p_time.add_argument("--asset-index", type=int, default=None, help="only one asset by 0-based index")
    p_time.add_argument("--match", default="", help="only assets whose URL contains this text")
    p_time.add_argument("--copies", type=int, default=None, help="override the selected asset to print exactly this many copies")
    p_time.add_argument("--confirm", action="store_true", help="actually clear the queue, print, and record timing")
    p_time.add_argument("--poll-seconds", type=float, default=1.0)
    p_time.add_argument("--idle-refresh-seconds", type=float, default=30.0)
    p_time.set_defaults(func=cmd_time_order)

    p_est = sub.add_parser(
        "estimate-unfulfilled-time",
        help="count remaining printable sheets across unfulfilled orders and estimate completion time",
    )
    p_est.add_argument("--limit", type=int, default=100)
    p_est.add_argument("--sheet-seconds", type=float, default=162.0)
    p_est.add_argument("--refill-every-sheets", type=int, default=18)
    p_est.add_argument("--refill-seconds", type=float, default=120.0)
    p_est.add_argument("--fulfillment-status", default="unfulfilled")
    p_est.add_argument("--require-tag", action="append", default=[])
    p_est.add_argument("--exclude-tag", action="append", default=[])
    p_est.add_argument("--show-orders", action="store_true")
    p_est.add_argument("--show-skipped", action="store_true")
    p_est.set_defaults(func=cmd_estimate_unfulfilled_time)

    p_clear = sub.add_parser(
        "clear-order",
        help="clear the live queue and delete one order's local ledger/prep state",
    )
    p_clear.add_argument("--order", required=True)
    p_clear.add_argument("--confirm", action="store_true", help="actually clear the queue and delete local state")
    p_clear.set_defaults(func=cmd_clear_order)

    p_status = sub.add_parser("status", help="show the live jobs table")
    p_status.set_defaults(func=cmd_status)

    p_rec = sub.add_parser("reconcile", help="update sheet statuses; label order when all printed")
    p_rec.add_argument("--order", required=True)
    p_rec.add_argument("--confirm", action="store_true", help="write the 'Stickers Printed' label")
    p_rec.set_defaults(func=cmd_reconcile)

    p_watch = sub.add_parser(
        "watch",
        help="monitor a queued order, auto-refresh the queue, and notify on failures",
    )
    p_watch.add_argument("--order", required=True)
    p_watch.add_argument(
        "--confirm",
        action="store_true",
        help="write the 'Stickers Printed' label when all sheets complete",
    )
    p_watch.add_argument("--poll-seconds", type=float, default=2.0)
    p_watch.add_argument("--idle-refresh-seconds", type=float, default=30.0)
    p_watch.set_defaults(func=cmd_watch)

    p_daemon = sub.add_parser(
        "daemon",
        help="keep polling Shopify for printable orders and monitor printer status continuously",
    )
    p_daemon.add_argument("--interval", type=float, default=120.0)
    p_daemon.add_argument("--limit", type=int, default=100)
    p_daemon.add_argument("--poll-seconds", type=float, default=2.0)
    p_daemon.add_argument("--idle-refresh-seconds", type=float, default=30.0)
    p_daemon.add_argument("--q-hold-seconds", type=float, default=1.5)
    p_daemon.add_argument("--require-tag", action="append", default=[])
    p_daemon.add_argument("--exclude-tag", action="append", default=[])
    p_daemon.add_argument("--fulfillment-status", default="")
    p_daemon.add_argument(
        "--no-prefetch",
        action="store_true",
        help="disable pre-staging the next order's sheets while the current order is still printing",
    )
    p_daemon.set_defaults(func=cmd_daemon)

    p_supplies = sub.add_parser("supplies", help="show the 32-sheet cycle or record a paper or ink refill")
    p_supplies.add_argument("--refilled", choices=("paper", "ink", "both"))
    p_supplies.set_defaults(func=cmd_supplies)

    p_test = sub.add_parser(
        "test-click-flow",
        help="open the app, bring it forward, and run only the queue click flow",
    )
    p_test.add_argument("--threshold", type=float, default=0.88)
    p_test.add_argument("--click-pause", type=float, default=0.1)
    p_test.add_argument("--step-delay", type=float, default=0.6)
    p_test.set_defaults(func=cmd_test_click_flow)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
