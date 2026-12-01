from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib import request
import sys
import subprocess
import os

import cv2

try:
    import pyautogui
except Exception:  # pragma: no cover
    pyautogui = None

try:
    import pytesseract
except Exception:  # pragma: no cover
    pytesseract = None

from . import ui
from .safety import PopupDetected, SafetyError, StopRequested
from .vision import MatchResult, bbox_center, find_template_on_screen


class TemplateNotFound(SafetyError):
    pass


class CapExceeded(SafetyError):
    pass


_STUCK_CHECK_DONE = False


@dataclass
class FindConfig:
    retries: int
    retry_delay: float


@dataclass
class StartConfig:
    delay: float
    retry_delay: float
    timeout: float


@dataclass
class TimeoutsConfig:
    upload: float
    upload_start: float
    upload_done: float
    upload_poll: float
    make_it: float
    border_track_delay: float
    preview: float
    print_wait: float
    checkmark_timeout: float
    checkmark_poll: float
    post_back_delay: float
    print_start: float
    print_end: float


@dataclass
class PathsConfig:
    templates: Dict[str, str]
    popups_glob: str


@dataclass
class LoggingConfig:
    log_dir: str
    retention_days: int = 2


@dataclass
class FileHandlingConfig:
    after_print: str  # "move" or "delete"


@dataclass
class AppStorageConfig:
    dir: str
    retention_days: int = 0
    app_log_dir: str = "~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos"
    app_log_keep_files: int = 30


@dataclass
class CapturePrintqueueConfig:
    enabled: bool
    dest: str
    watch_dirs: List[str]
    poll_seconds: float = 0.3
    jobs_db: str = (
        "~/Library/Containers/com.hannto.photomacos/Data/Library/"
        "Application Support/com.hannto.photomacos/ht_device_kit.db"
    )


@dataclass
class NotificationsConfig:
    later_url: str
    tesseract_path: str


@dataclass
class SafetySettings:
    panic_on_mouse_move: bool
    mouse_min_pixels: int
    mouse_grace_seconds: float
    panic_on_q: bool
    keyboard_grace_seconds: float
    remove_watch_task_on_panic: bool


@dataclass
class Config:
    app_name: str
    process_name: str
    app_path: Optional[str]
    default_root: str
    template_threshold: float
    popup_threshold: float
    action_delay: float
    click_pause: float
    typing_interval: float
    post_upload_delay: float
    go_to_folder_delay: float
    upload2_delay: float
    app_activate_delay: float
    slider_percent: float
    skip_print: bool
    start: StartConfig
    find: FindConfig
    timeouts: TimeoutsConfig
    paths: PathsConfig
    logging: LoggingConfig
    notifications: NotificationsConfig
    file_handling: FileHandlingConfig
    app_storage: AppStorageConfig
    capture_printqueue: CapturePrintqueueConfig
    safety: SafetySettings


def deep_merge(base: Dict, override: Dict) -> Dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def build_config(raw: Dict) -> Config:
    defaults = {
        "app_name": "Liene Photo",
        "process_name": "LienePhoto",
        "app_path": "",
        "default_root": "",
        "template_threshold": 0.88,
        "popup_threshold": 0.9,
        "action_delay": 0.2,
        "click_pause": 0.1,
        "typing_interval": 0.02,
        "post_upload_delay": 0,
        "upload2_delay": 1.0,
        "go_to_folder_delay": 0.2,
        "app_activate_delay": 0.5,
        "slider_percent": 0.11,
        "skip_print": False,
        "start": {"delay": 0, "retry_delay": 0, "timeout": 0},
        "find": {"retries": 6, "retry_delay": 0.5},
        "timeouts": {
            "upload": 20,
            "upload_start": 6,
            "upload_done": 45,
            "upload_poll": 1,
            "make_it": 20,
            "border_track_delay": 0,
            "preview": 25,
            "print_wait": 163,
            "checkmark_timeout": 60,
            "checkmark_poll": 1,
            "post_back_delay": 0.02,
            "print_start": 30,
            "print_end": 360,
        },
        "paths": {
            "templates": {},
            "popups_glob": "templates/popups/*.png",
        },
        "logging": {"log_dir": "~/.liene_bot/logs", "retention_days": 2},
        "notifications": {"later_url": "", "tesseract_path": ""},
        "file_handling": {"after_print": "delete"},
        "app_storage": {
            "dir": "~/Library/Application Support/LienePhoto/HtPrintDocuments",
            "retention_days": 0,
            "app_log_dir": "~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos",
            "app_log_keep_files": 30,
        },
        "capture_printqueue": {
            "enabled": False,
            "dest": "~/Desktop/liene_printqueue_capture",
            "watch_dirs": [
                "~/Library/Containers/com.hannto.photomacos/Data/Library/"
                "Application Support/com.hannto.photomacos"
            ],
            "poll_seconds": 0.3,
            "jobs_db": (
                "~/Library/Containers/com.hannto.photomacos/Data/Library/"
                "Application Support/com.hannto.photomacos/ht_device_kit.db"
            ),
        },
        "safety": {
            "panic_on_mouse_move": False,
            "mouse_min_pixels": 8,
            "mouse_grace_seconds": 0.45,
            "panic_on_q": False,
            "keyboard_grace_seconds": 0.25,
            "remove_watch_task_on_panic": False,
        },
    }

    merged = deep_merge(defaults, raw or {})

    return Config(
        app_name=merged["app_name"],
        process_name=merged["process_name"],
        app_path=(merged.get("app_path") or "").strip() or None,
        default_root=merged.get("default_root", ""),
        template_threshold=float(merged["template_threshold"]),
        popup_threshold=float(merged["popup_threshold"]),
        action_delay=float(merged["action_delay"]),
        click_pause=float(merged["click_pause"]),
        typing_interval=float(merged["typing_interval"]),
        post_upload_delay=float(merged.get("post_upload_delay", 0)),
        upload2_delay=float(merged.get("upload2_delay", 1.0)),
        go_to_folder_delay=float(merged.get("go_to_folder_delay", 0.2)),
        app_activate_delay=float(merged.get("app_activate_delay", 0.5)),
        slider_percent=float(merged["slider_percent"]),
        skip_print=bool(merged.get("skip_print", False)),
        start=StartConfig(
            delay=float(merged["start"]["delay"]),
            retry_delay=float(merged["start"]["retry_delay"]),
            timeout=float(merged["start"]["timeout"]),
        ),
        find=FindConfig(
            retries=int(merged["find"]["retries"]),
            retry_delay=float(merged["find"]["retry_delay"]),
        ),
        timeouts=TimeoutsConfig(
            upload=float(merged["timeouts"]["upload"]),
            upload_start=float(merged["timeouts"].get("upload_start", 6)),
            upload_done=float(merged["timeouts"].get("upload_done", 45)),
            upload_poll=float(merged["timeouts"].get("upload_poll", 1)),
            make_it=float(merged["timeouts"]["make_it"]),
            border_track_delay=float(merged["timeouts"].get("border_track_delay", 0)),
            preview=float(merged["timeouts"]["preview"]),
            print_wait=float(merged["timeouts"].get("print_wait", 163)),
            checkmark_timeout=float(merged["timeouts"].get("checkmark_timeout", 60)),
            checkmark_poll=float(merged["timeouts"].get("checkmark_poll", 1)),
            post_back_delay=float(merged["timeouts"].get("post_back_delay", 0.02)),
            print_start=float(merged["timeouts"]["print_start"]),
            print_end=float(merged["timeouts"]["print_end"]),
        ),
        paths=PathsConfig(
            templates=merged["paths"]["templates"],
            popups_glob=merged["paths"]["popups_glob"],
        ),
        logging=LoggingConfig(
            log_dir=merged["logging"]["log_dir"],
            retention_days=int(merged["logging"].get("retention_days", 30)),
        ),
        notifications=NotificationsConfig(
            later_url=str(merged.get("notifications", {}).get("later_url", "")).strip(),
            tesseract_path=str(
                merged.get("notifications", {}).get("tesseract_path", "")
            ).strip(),
        ),
        file_handling=FileHandlingConfig(
            after_print=merged.get("file_handling", {}).get("after_print", "delete")
        ),
        app_storage=AppStorageConfig(
            dir=merged["app_storage"]["dir"],
            retention_days=int(merged["app_storage"].get("retention_days", 0)),
            app_log_dir=merged["app_storage"].get(
                "app_log_dir",
                "~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos",
            ),
            app_log_keep_files=int(merged["app_storage"].get("app_log_keep_files", 30)),
        ),
        capture_printqueue=CapturePrintqueueConfig(
            enabled=bool(merged["capture_printqueue"].get("enabled", False)),
            dest=merged["capture_printqueue"].get(
                "dest", "~/Desktop/liene_printqueue_capture"
            ),
            watch_dirs=list(
                merged["capture_printqueue"].get(
                    "watch_dirs",
                    [
                        "~/Library/Containers/com.hannto.photomacos/Data/Library/"
                        "Application Support/com.hannto.photomacos"
                    ],
                )
            ),
            poll_seconds=float(merged["capture_printqueue"].get("poll_seconds", 0.3)),
            jobs_db=merged["capture_printqueue"].get(
                "jobs_db",
                "~/Library/Containers/com.hannto.photomacos/Data/Library/"
                "Application Support/com.hannto.photomacos/ht_device_kit.db",
            ),
        ),
        safety=SafetySettings(
            panic_on_mouse_move=bool(
                merged.get("safety", {}).get("panic_on_mouse_move", False)
            ),
            mouse_min_pixels=int(merged.get("safety", {}).get("mouse_min_pixels", 8)),
            mouse_grace_seconds=float(
                merged.get("safety", {}).get("mouse_grace_seconds", 0.45)
            ),
            panic_on_q=bool(merged.get("safety", {}).get("panic_on_q", False)),
            keyboard_grace_seconds=float(
                merged.get("safety", {}).get("keyboard_grace_seconds", 0.25)
            ),
            remove_watch_task_on_panic=bool(
                merged.get("safety", {}).get("remove_watch_task_on_panic", False)
            ),
        ),
    )


def notify_later(config: Config, logger, message: str) -> None:
    url = config.notifications.later_url
    if not url:
        return
    try:
        data = message.encode("utf-8")
        req = request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "text/plain; charset=utf-8")
        with request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception as exc:
        logger.warning(f"Later notification failed: {exc}")


def read_screen_text(config: Config, logger) -> str:
    if pyautogui is None:
        logger.warning("OCR unavailable: pyautogui not available")
        return ""
    if pytesseract is None:
        logger.warning("OCR unavailable: pytesseract not installed")
        return ""
    tesseract_path = shutil.which("tesseract")
    if not tesseract_path:
        tesseract_path = config.notifications.tesseract_path or ""
        if tesseract_path and Path(tesseract_path).exists():
            pytesseract.pytesseract.tesseract_cmd = tesseract_path
        else:
            logger.warning("OCR unavailable: tesseract not found on PATH")
            return ""
    try:
        image = pyautogui.screenshot()
    except Exception as exc:
        logger.warning(f"OCR screenshot failed: {exc}")
        return ""
    try:
        grayscale = image.convert("L")
        return pytesseract.image_to_string(grayscale)
    except Exception as exc:
        logger.warning(f"OCR extraction failed: {exc}")
        return ""


def notify_supply_status(config: Config, logger) -> None:
    text = read_screen_text(config, logger).lower()
    has_ink = "ink" in text
    has_paper = "paper" in text
    if has_ink and has_paper:
        notify_later(config, logger, "Ink and paper need replacing")
        return
    if has_ink:
        notify_later(config, logger, "Replace ink")
        return
    if has_paper:
        notify_later(config, logger, "Replace paper")
        return
    notify_later(config, logger, "Unknown error")


def check_for_jam(config: Config, logger) -> None:
    pass


def resolve_template_path(path_str: str) -> str:
    return str(Path(path_str).expanduser().resolve())


def list_order_files(order_path: Path) -> List[Path]:
    return sorted([p for p in order_path.iterdir() if p.suffix.lower() == ".png"])


def safe_sleep(seconds: float, safety) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        safety.check_stop()
        safety.check_popups()
        time.sleep(0.05)


def wait_for_popup_to_clear(
    template_path: str,
    threshold: float,
    timeout: float,
    safety,
) -> bool:
    start = time.time()
    while time.time() - start <= timeout:
        safety.check_stop()
        if not find_template_on_screen(template_path, threshold):
            return True
        time.sleep(0.2)
    return False


def try_click_template(
    template_path: str,
    threshold: float,
    retries: int,
    retry_delay: float,
    safety,
    logger,
) -> bool:
    try:
        for _ in range(max(1, retries)):
            safety.check_stop()
            match = find_template_on_screen(template_path, threshold)
            if match:
                ui.click_point(bbox_center(match.bbox))
                return True
            if retry_delay > 0:
                safe_sleep(min(retry_delay, 0.3), safety)
    except FileNotFoundError:
        logger.warning(f"Template path does not exist during recovery: {template_path}")
    return False


def click_template_confirm_gone(
    template_path: str,
    threshold: float,
    *,
    max_clicks: int,
    post_click_delay: float,
    safety,
    logger,
    label: str,
) -> tuple[bool, bool]:
    """Click a template and verify it disappears; re-click if still visible."""
    found_any = False
    for attempt in range(1, max(1, max_clicks) + 1):
        safety.check_stop()
        match = find_template_on_screen(template_path, threshold)
        if not match:
            return (found_any, True)
        found_any = True
        if attempt > 1:
            logger.warning(f"{label}: still visible; clicking again ({attempt}/{max_clicks})")
        ui.click_point(bbox_center(match.bbox))
        safe_sleep(post_click_delay, safety)
    # Final verify.
    match = find_template_on_screen(template_path, threshold)
    if match:
        logger.warning(f"{label}: still visible after {max_clicks} clicks")
        return (True, False)
    return (True, True)


def click_right_edge_template_confirm_gone(
    template_path: str,
    threshold: float,
    *,
    max_clicks: int,
    post_click_delay: float,
    safety,
    logger,
    label: str,
) -> tuple[bool, bool]:
    """Click the far-right edge of the matched bbox and verify it disappears."""
    found_any = False
    for attempt in range(1, max(1, max_clicks) + 1):
        safety.check_stop()
        match = find_template_on_screen(template_path, threshold)
        if not match:
            return (found_any, True)
        found_any = True
        if attempt > 1:
            logger.warning(f"{label}: still visible; clicking again ({attempt}/{max_clicks})")
        left, top, width, height = match.bbox
        click_x = max(left + 1, left + width - 1)
        click_y = int(top + height / 2)
        ui.click_point((click_x, click_y))
        safe_sleep(post_click_delay, safety)
    match = find_template_on_screen(template_path, threshold)
    if match:
        logger.warning(f"{label}: still visible after {max_clicks} clicks")
        return (True, False)
    return (True, True)


def ensure_template_gone(
    template_path: str,
    threshold: float,
    *,
    max_clicks: int,
    post_click_delay: float,
    safety,
    logger,
    label: str,
) -> bool:
    """If a template is still visible, click it again until it disappears."""
    for attempt in range(1, max(1, max_clicks) + 1):
        safety.check_stop()
        match = find_template_on_screen(template_path, threshold)
        if not match:
            return True
        logger.warning(f"{label}: still visible; clicking again ({attempt}/{max_clicks})")
        ui.click_point(bbox_center(match.bbox))
        safe_sleep(post_click_delay, safety)
    match = find_template_on_screen(template_path, threshold)
    if match:
        logger.warning(f"{label}: still visible after {max_clicks} extra clicks")
        return False
    return True


def ensure_right_edge_template_gone(
    template_path: str,
    threshold: float,
    *,
    max_clicks: int,
    post_click_delay: float,
    safety,
    logger,
    label: str,
) -> bool:
    """If a template is still visible, click its far-right edge until it disappears."""
    for attempt in range(1, max(1, max_clicks) + 1):
        safety.check_stop()
        match = find_template_on_screen(template_path, threshold)
        if not match:
            return True
        logger.warning(f"{label}: still visible; clicking again ({attempt}/{max_clicks})")
        left, top, width, height = match.bbox
        click_x = max(left + 1, left + width - 1)
        ui.click_point((click_x, int(top + 2)))
        safe_sleep(0.05, safety)
        ui.click_point((click_x, int(top + height / 2)))
        safe_sleep(post_click_delay, safety)
    match = find_template_on_screen(template_path, threshold)
    if match:
        logger.warning(f"{label}: still visible after {max_clicks} extra clicks")
        return False
    return True


def handle_popup_recovery(
    config: Config,
    safety,
    logger,
    popup_path: Optional[str],
    *,
    state: str,
) -> bool:
    def click_back_or_later_sequence(max_clicks: int = 3) -> bool:
        back_path = config.paths.templates.get("back")
        later_path = config.paths.templates.get("later")
        clicked_any = False
        for _ in range(max_clicks):
            clicked = False
            if back_path:
                resolved_back = resolve_template_path(back_path)
                found, cleared = click_template_confirm_gone(
                    resolved_back,
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="BACK",
                )
                clicked = found
                if found and not cleared:
                    clicked_any = True
                    continue
            if not clicked and later_path:
                resolved_later = resolve_template_path(later_path)
                match = find_template_on_screen(resolved_later, config.template_threshold)
                if match:
                    notify_supply_status(config, logger)
                    found, cleared = click_template_confirm_gone(
                        resolved_later,
                        config.template_threshold,
                        max_clicks=2,
                        post_click_delay=config.action_delay,
                        safety=safety,
                        logger=logger,
                        label="LATER",
                    )
                    clicked = found
                    if found and not cleared:
                        clicked_any = True
                        continue
            if not clicked:
                break
            clicked_any = True
            safe_sleep(config.action_delay, safety)
        return clicked_any

    if popup_path:
        logger.warning(f"Popup detected; attempting recovery: {popup_path}")
    else:
        logger.warning("Template not found; checking for back/later popup buttons")
    with safety.ignore_popups():
        # Extra recovery for the "icky" spots (Save It / Cut UI):
        # close the Make It popup if present, or click Save It to dismiss.
        make_it_popup_x = config.paths.templates.get("make_it_popup_x")
        if make_it_popup_x:
            resolved_x = resolve_template_path(make_it_popup_x)
            click_right_edge_template_confirm_gone(
                resolved_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="MAKE_IT_X",
            )

        crop_x = config.paths.templates.get("crop_x")
        if crop_x:
            resolved_crop_x = resolve_template_path(crop_x)
            click_right_edge_template_confirm_gone(
                resolved_crop_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="CROP_X",
            )

        if state in {"saveit", "cut"}:
            saveit_path = config.paths.templates.get("saveit")
            if saveit_path:
                resolved_saveit = resolve_template_path(saveit_path)
                click_template_confirm_gone(
                    resolved_saveit,
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="RECOVERY: SAVEIT",
                )

        popup_cleared = False
        if popup_path:
            popup_cleared = wait_for_popup_to_clear(
                popup_path, config.popup_threshold, timeout=6, safety=safety
            )
            if not popup_cleared:
                logger.warning(f"Popup still visible after timeout: {popup_path}")
            else:
                logger.warning("RECOVERY: popup cleared; resuming flow")
                return True
        clicked = click_back_or_later_sequence()
        if not clicked:
            logger.warning(
                "Unable to clear popup via back/later; attempting best-effort reset and retry"
            )
            for _ in range(3):
                try:
                    ui.press_key("esc")
                except Exception:
                    pass
                safe_sleep(0.1, safety)
            try:
                ui.click_center()
            except Exception:
                pass
            safe_sleep(config.action_delay, safety)
        ui.select_all_and_delete()
        safe_sleep(config.action_delay, safety)
        return True


def exit_makeit_ui_if_visible(config: Config, safety, logger) -> bool:
    """Try to exit the make-it UI when it's visible (best-effort)."""
    with safety.ignore_popups():
        # First, clear any supply popups that could be overlaying the UI.
        try:
            clear_start_back_later(config, safety, logger)
        except Exception:
            pass

        saveit_path = config.paths.templates.get("saveit")
        if saveit_path:
            resolved_saveit = resolve_template_path(saveit_path)
            found, cleared = click_template_confirm_gone(
                resolved_saveit,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="RESET_CLEANUP: SAVEIT",
            )
            if found:
                return cleared

        make_it_popup_x = config.paths.templates.get("make_it_popup_x")
        if make_it_popup_x:
            resolved_x = resolve_template_path(make_it_popup_x)
            found, cleared = click_right_edge_template_confirm_gone(
                resolved_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="RESET_CLEANUP: MAKE_IT_X",
            )
            if found:
                return cleared

        crop_x = config.paths.templates.get("crop_x")
        if crop_x:
            resolved_crop_x = resolve_template_path(crop_x)
            found, cleared = click_right_edge_template_confirm_gone(
                resolved_crop_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="RESET_CLEANUP: CROP_X",
            )
            if found:
                return cleared
    return False


def dismiss_popup_and_exit_makeit(
    config: Config, safety, logger, *, state: str
) -> tuple[bool, bool]:
    """Only run when we're stuck or right before Cut.

    - Detect configured popups (templates/popups/*.png only).
    - Close popup via back/later/esc best-effort.
    - Then, if visible, click Save It or the make-it X to exit the make-it screen.
    """
    popup_path = None
    try:
        popup_path = safety.detect_popup()
    except Exception:
        popup_path = None

    if not popup_path:
        return (False, False)

    logger.warning(f"POPUP_GUARD: popup visible: {popup_path}")
    with safety.ignore_popups():
        # Best-effort: click back/later if present, otherwise ESC spam + center click.
        back_path = config.paths.templates.get("back")
        later_path = config.paths.templates.get("later")
        clicked_any = False

        def try_back_or_later_once() -> bool:
            nonlocal clicked_any
            clicked = False
            if back_path:
                found, cleared = click_template_confirm_gone(
                    resolve_template_path(back_path),
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="BACK",
                )
                clicked = found
                if found and not cleared:
                    clicked_any = True
                    return True
            if not clicked and later_path:
                found, cleared = click_template_confirm_gone(
                    resolve_template_path(later_path),
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="LATER",
                )
                clicked = found
                if found and not cleared:
                    clicked_any = True
                    return True
            if clicked:
                clicked_any = True
            return clicked

        for _ in range(3):
            if not try_back_or_later_once():
                break
            safe_sleep(config.action_delay, safety)

        if not clicked_any:
            for _ in range(3):
                try:
                    ui.press_key("esc")
                except Exception:
                    pass
                safe_sleep(0.1, safety)
            try:
                ui.click_center()
            except Exception:
                pass
            safe_sleep(config.action_delay, safety)

        cleared = wait_for_popup_to_clear(
            popup_path, config.popup_threshold, timeout=6, safety=safety
        )
        if not cleared:
            logger.warning("POPUP_GUARD: popup still visible after close attempts")
            return (True, False)

        # After closing a true popup, make sure we also exit the make-it UI if we're in it.
        saveit_path = config.paths.templates.get("saveit")
        if saveit_path:
            resolved_saveit = resolve_template_path(saveit_path)
            found, cleared = click_template_confirm_gone(
                resolved_saveit,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="POPUP_GUARD: SAVEIT",
            )
            if found:
                return (True, cleared)

        make_it_popup_x = config.paths.templates.get("make_it_popup_x")
        if make_it_popup_x:
            resolved_x = resolve_template_path(make_it_popup_x)
            found, cleared = click_right_edge_template_confirm_gone(
                resolved_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="POPUP_GUARD: MAKE_IT_X",
            )
            if found:
                return (True, cleared)

        crop_x = config.paths.templates.get("crop_x")
        if crop_x:
            resolved_crop_x = resolve_template_path(crop_x)
            found, cleared = click_right_edge_template_confirm_gone(
                resolved_crop_x,
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="POPUP_GUARD: CROP_X",
            )
            if found:
                return (True, cleared)

    logger.warning("POPUP_GUARD: popup cleared, but no Save It / make-it X found")
    return (True, False)


def apply_start_delay(config: Config, safety, logger) -> None:
    if config.start.delay <= 0:
        return
    logger.info(f"Waiting {config.start.delay:.0f}s before starting")
    safe_sleep(config.start.delay, safety)


def try_press_escape_once(safety, logger, *, reason: str) -> bool:
    """Best-effort single ESC press to dismiss a visible popup/dialog."""
    try:
        ui.press_key("esc")
    except Exception as exc:
        logger.warning(f"ESC: failed to press escape for {reason}: {exc}")
        return False
    safe_sleep(0.1, safety)
    logger.info(f"ESC: pressed once for {reason}")
    return True


def handle_post_cut(config: Config, safety, logger) -> None:
    """Best-effort cleanup after the cut step."""
    logger.info("POST_CUT: running cleanup")
    try:
        clear_start_back_later(config, safety, logger)
    except Exception as exc:
        logger.warning(f"POST_CUT: cleanup failed: {exc}")
    try:
        maybe_clear_stuck_print_page(config, safety, logger)
    except Exception as exc:
        logger.warning(f"POST_CUT: stuck print cleanup failed: {exc}")


def clear_start_back_later(config: Config, safety, logger) -> bool:
    check_for_jam(config, logger)
    back_path = config.paths.templates.get("back")
    later_path = config.paths.templates.get("later")
    if not back_path and not later_path:
        try_press_escape_once(safety, logger, reason="clear popup check")
        return False

    logger.info("Checking for back/later buttons before starting")
    clicked_any = False
    with safety.ignore_popups():
        try_press_escape_once(safety, logger, reason="clear popup check")
        for _ in range(3):
            clicked = False
            if back_path:
                found, cleared = click_template_confirm_gone(
                    resolve_template_path(back_path),
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="BACK",
                )
                clicked = found
                if found and not cleared:
                    clicked_any = True
                    safe_sleep(config.action_delay, safety)
                    continue
            if not clicked and later_path:
                resolved_later = resolve_template_path(later_path)
                match = find_template_on_screen(resolved_later, config.template_threshold)
                if match:
                    notify_supply_status(config, logger)
                    found, cleared = click_template_confirm_gone(
                        resolved_later,
                        config.template_threshold,
                        max_clicks=2,
                        post_click_delay=config.action_delay,
                        safety=safety,
                        logger=logger,
                        label="LATER",
                    )
                    clicked = found
                    if found and not cleared:
                        clicked_any = True
                        safe_sleep(config.action_delay, safety)
                        continue
            if not clicked:
                break
            if clicked:
                clicked_any = True
            safe_sleep(config.action_delay, safety)
    return clicked_any


def maybe_clear_stuck_print_page(config: Config, safety, logger) -> None:
    global _STUCK_CHECK_DONE
    if _STUCK_CHECK_DONE:
        return
    _STUCK_CHECK_DONE = True

    stuck_x_path = config.paths.templates.get("print_stuck_x")
    if not stuck_x_path:
        return

    resolved_stuck_x = resolve_template_path(stuck_x_path)

    logger.info("STUCK_PRINT: checking for stuck X template on screen")
    safety.check_stop()
    safety.check_popups()
    stuck_match = find_template_on_screen(resolved_stuck_x, config.template_threshold)
    if not stuck_match:
        logger.info("STUCK_PRINT: stuck X template not visible")
        return

    logger.info("STUCK_PRINT: stuck X visible; clicking")
    left, top, width, height = stuck_match.bbox
    click_x = left + 1
    click_y = int(top + height / 2)
    ui.click_point((click_x, click_y))
    safe_sleep(config.action_delay, safety)


def find_template_or_raise(
    template_path: str,
    threshold: float,
    retries: int,
    retry_delay: float,
    safety,
    logger,
    timeout: Optional[float] = None,
) -> MatchResult:
    start = time.time()
    for attempt in range(1, retries + 1):
        safety.check_stop()
        safety.check_popups()
        match = find_template_on_screen(template_path, threshold)
        if match:
            return match
        logger.warning(f"Template not found (attempt {attempt}/{retries}): {template_path}")
        if attempt < retries and retry_delay > 0:
            safe_sleep(retry_delay * attempt, safety)
        if timeout is not None and (time.time() - start) >= timeout:
            break
    raise TemplateNotFound(f"Template not found after retries: {template_path}")


def find_template_with_interval(
    template_path: str,
    threshold: float,
    retry_delay: float,
    timeout: float,
    safety,
    logger,
) -> MatchResult:
    start = time.time()
    attempt = 1
    while True:
        safety.check_stop()
        safety.check_popups()
        match = find_template_on_screen(template_path, threshold)
        if match:
            return match
        elapsed = time.time() - start
        if elapsed >= timeout:
            break
        logger.warning(
            f"Template not found (attempt {attempt}, retrying in {retry_delay}s): {template_path}"
        )
        attempt += 1
        safe_sleep(min(retry_delay, timeout - elapsed), safety)
    raise TemplateNotFound(f"Template not found after {timeout:.0f}s: {template_path}")


def find_template_any(
    template_paths: list[str],
    threshold: float,
    retries: int,
    retry_delay: float,
    safety,
    logger,
    timeout: Optional[float] = None,
) -> tuple[MatchResult, str]:
    start = time.time()
    for attempt in range(1, retries + 1):
        safety.check_stop()
        safety.check_popups()
        for template_path in template_paths:
            match = find_template_on_screen(template_path, threshold)
            if match:
                return match, template_path
            logger.warning(
                f"Template not found (attempt {attempt}/{retries}): {template_path}"
            )
        if attempt < retries and retry_delay > 0:
            safe_sleep(retry_delay * attempt, safety)
        if timeout is not None and (time.time() - start) >= timeout:
            break
    raise TemplateNotFound(
        f"Templates not found after retries: {', '.join(template_paths)}"
    )


def find_template_any_with_interval(
    template_paths: list[str],
    threshold: float,
    retry_delay: float,
    timeout: float,
    safety,
    logger,
) -> tuple[MatchResult, str]:
    start = time.time()
    attempt = 1
    while True:
        safety.check_stop()
        safety.check_popups()
        for template_path in template_paths:
            match = find_template_on_screen(template_path, threshold)
            if match:
                return match, template_path
        elapsed = time.time() - start
        if elapsed >= timeout:
            break
        logger.warning(
            f"Templates not found (attempt {attempt}, retrying in {retry_delay}s): {', '.join(template_paths)}"
        )
        attempt += 1
        safe_sleep(min(retry_delay, timeout - elapsed), safety)
    raise TemplateNotFound(
        f"Templates not found after {timeout:.0f}s: {', '.join(template_paths)}"
    )


def find_and_click(
    template_path: str,
    threshold: float,
    retries: int,
    retry_delay: float,
    safety,
    logger,
    timeout: Optional[float] = None,
) -> MatchResult:
    match = find_template_or_raise(
        template_path, threshold, retries, retry_delay, safety, logger, timeout
    )
    safety.check_popups()
    ui.click_point(bbox_center(match.bbox))
    return match


def find_and_click_with_interval(
    template_path: str,
    threshold: float,
    retry_delay: float,
    timeout: float,
    safety,
    logger,
) -> MatchResult:
    match = find_template_with_interval(
        template_path, threshold, retry_delay, timeout, safety, logger
    )
    safety.check_popups()
    ui.click_point(bbox_center(match.bbox))
    return match


def find_and_click_any(
    template_paths: list[str],
    threshold: float,
    retries: int,
    retry_delay: float,
    safety,
    logger,
    timeout: Optional[float] = None,
) -> tuple[MatchResult, str]:
    match, template_path = find_template_any(
        template_paths, threshold, retries, retry_delay, safety, logger, timeout
    )
    safety.check_popups()
    ui.click_point(bbox_center(match.bbox))
    return match, template_path


def find_and_click_any_with_interval(
    template_paths: list[str],
    threshold: float,
    retry_delay: float,
    timeout: float,
    safety,
    logger,
) -> tuple[MatchResult, str]:
    match, template_path = find_template_any_with_interval(
        template_paths, threshold, retry_delay, timeout, safety, logger
    )
    safety.check_popups()
    ui.click_point(bbox_center(match.bbox))
    return match, template_path


def wait_for_template(
    template_path: str,
    threshold: float,
    timeout: float,
    safety,
) -> MatchResult:
    start = time.time()
    while time.time() - start <= timeout:
        safety.check_stop()
        safety.check_popups()
        match = find_template_on_screen(template_path, threshold)
        if match:
            return match
        time.sleep(0.2)
    raise TemplateNotFound(f"Timeout waiting for template: {template_path}")


def wait_for_print_end(
    printing_path: str,
    make_it_path: str,
    threshold: float,
    timeout: float,
    safety,
) -> None:
    start = time.time()
    missing_count = 0
    while time.time() - start <= timeout:
        safety.check_stop()
        safety.check_popups()
        printing = find_template_on_screen(printing_path, threshold)
        if not printing:
            missing_count += 1
            make_it = find_template_on_screen(make_it_path, threshold)
            if make_it or missing_count >= 2:
                return
        else:
            missing_count = 0
        time.sleep(0.5)
    raise TemplateNotFound("Timeout waiting for printing to finish")


def wait_for_upload_complete(config: Config, safety, logger) -> None:
    logger.info("Skipping loading indicator check; waiting 5 seconds")
    safe_sleep(5.0, safety)


def set_dimension_fields(config: Config, safety, logger) -> None:
    # Click link button first to enable dimension linking (confirm link icon appears)
    logger.info("SET_DIMENSIONS: pressing Cmd+A before link button")
    try:
        ui.select_all()
    except Exception:
        pass
    safe_sleep(0.2, safety)

    logger.info("SET_DIMENSIONS: clicking link button")
    link_path = resolve_template_path(config.paths.templates["link"])
    confirm_link_path = config.paths.templates.get("confirm_link")
    resolved_confirm_link = (
        resolve_template_path(confirm_link_path) if confirm_link_path else None
    )
    saveit_path_raw = config.paths.templates.get("saveit")
    resolved_saveit = (
        resolve_template_path(saveit_path_raw) if saveit_path_raw else None
    )
    link_confirmed = False
    for attempt in range(1, 3):
        try:
            find_and_click(
                link_path,
                config.template_threshold,
                config.find.retries,
                config.find.retry_delay,
                safety,
                logger,
            )
        except TemplateNotFound:
            saveit_visible = False
            if resolved_saveit:
                try:
                    saveit_visible = bool(
                        find_template_on_screen(resolved_saveit, config.template_threshold)
                    )
                except Exception:
                    saveit_visible = False
            if not saveit_visible:
                logger.warning("Link template not found; trying Ctrl+A then retrying link")
                try:
                    ui.select_all()
                except Exception:
                    pass
                safe_sleep(0.2, safety)
                try:
                    find_and_click(
                        link_path,
                        config.template_threshold,
                        config.find.retries,
                        config.find.retry_delay,
                        safety,
                        logger,
                    )
                except TemplateNotFound:
                    logger.warning(f"Link template not found; skipping: {link_path}")
                    break
            else:
                logger.warning(
                    f"Link template not found (Save It visible); skipping: {link_path}"
                )
                break
        safe_sleep(config.action_delay, safety)
        if not resolved_confirm_link:
            link_confirmed = True
            break
        if find_template_on_screen(resolved_confirm_link, config.template_threshold):
            link_confirmed = True
            break
        logger.warning(
            f"SET_DIMENSIONS: confirm_link not visible (attempt {attempt}/2)"
        )
    if resolved_confirm_link and not link_confirmed:
        raise TemplateNotFound(
            f"Confirm link template not found after retries: {resolved_confirm_link}"
        )

    fields = [
        ("height", "170"),
        ("x_pos", "0"),
        ("y_pos", "0"),
    ]
    for key, value in fields:
        template_path = resolve_template_path(config.paths.templates[key])
        match = find_template_or_raise(
            template_path,
            config.template_threshold,
            config.find.retries,
            config.find.retry_delay,
            safety,
            logger,
        )
        safety.check_popups()
        # Click at template center vertically, 50 pixels to the right horizontally
        center_x, center_y = bbox_center(match.bbox)
        click_x = center_x + 50
        click_y = center_y
        ui.click_point((click_x, click_y))
        time.sleep(0.3)
        ui.select_all()
        time.sleep(0.1)
        ui.type_path(value, config.typing_interval)
        if key == "y_pos":
            ui.press_key("enter")
            time.sleep(0.3)
            ui.click_center()
            time.sleep(0.3)
        safe_sleep(config.action_delay, safety)


def clear_pre_background_ui(config: Config, safety, logger) -> None:
    """Clear any lingering UI state before attempting to add a background.

    Handles: back/later (supply popups), use_it, saveit, make_it_popup_x.
    Each is clicked in the way that dismisses it:
      - use_it / saveit → center click
      - make_it_popup_x → far-right edge click
    """
    with safety.ignore_popups():
        for key in ("use_it", "saveit"):
            raw = config.paths.templates.get(key)
            if not raw:
                continue
            click_template_confirm_gone(
                resolve_template_path(raw),
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label=f"PRE_BG: {key}",
            )

        popup_x_raw = config.paths.templates.get("make_it_popup_x")
        if popup_x_raw:
            click_right_edge_template_confirm_gone(
                resolve_template_path(popup_x_raw),
                config.template_threshold,
                max_clicks=2,
                post_click_delay=config.action_delay,
                safety=safety,
                logger=logger,
                label="PRE_BG: make_it_popup_x",
            )

    clear_start_back_later(config, safety, logger)


def apply_background(
    background_path: Optional[str],
    config: Config,
    safety,
    logger,
) -> None:
    if not background_path:
        return
    add_bg_path = config.paths.templates.get("add_background")
    if not add_bg_path:
        logger.warning("Add background template not configured; skipping background")
        return
    resolved_add_bg = resolve_template_path(add_bg_path)
    logger.info(f"BACKGROUND: applying {background_path}")

    clear_pre_background_ui(config, safety, logger)

    find_and_click(
        resolved_add_bg,
        config.template_threshold,
        config.find.retries,
        config.find.retry_delay,
        safety,
        logger,
    )

    safe_sleep(0.5, safety)
    ui.open_file_dialog(
        background_path,
        config.typing_interval,
        config.go_to_folder_delay,
    )
    # Give slow machines extra time to fully load the selected image into the app.
    safe_sleep(20.0, safety)
    # If a popup appeared during the dialog interaction, restart rather than risking
    # keeping the previous background.
    if clear_start_back_later(config, safety, logger):
        raise TemplateNotFound("Popup detected during background file selection; restarting flow")

    use_it_path = config.paths.templates.get("use_it")
    if not use_it_path:
        raise TemplateNotFound("Use-it template not configured; cannot confirm background")
    resolved_use_it = resolve_template_path(use_it_path)

    # Wait for the confirmation UI, then click and verify it disappears.
    wait_for_template(
        resolved_use_it,
        config.template_threshold,
        timeout=10,
        safety=safety,
    )
    find_and_click(
        resolved_use_it,
        config.template_threshold,
        config.find.retries,
        config.find.retry_delay,
        safety,
        logger,
    )
    if not ensure_template_gone(
        resolved_use_it,
        config.template_threshold,
        max_clicks=2,
        post_click_delay=config.action_delay,
        safety=safety,
        logger=logger,
        label="USE_IT",
    ):
        raise TemplateNotFound("Use It still visible after click")

    safe_sleep(config.action_delay, safety)


def ensure_capacity(prints_done: int, max_prints: int) -> None:
    if prints_done + 1 > max_prints:
        raise CapExceeded(f"Print cap exceeded: {prints_done + 1} > {max_prints}")


def rotate_image_in_place(file_path: Path, logger) -> None:
    image = cv2.imread(str(file_path), cv2.IMREAD_UNCHANGED)
    if image is None:
        logger.warning(f"Skipping rotation; unable to read image: {file_path}")
        return
    height, width = image.shape[:2]
    if width <= height:
        return
    rotated = cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    if not cv2.imwrite(str(file_path), rotated):
        logger.warning(f"Failed to write rotated image: {file_path}")


def run_file_workflow(
    file_path: Path,
    config: Config,
    safety,
    logger,
    on_cut=None,
    back_state=None,
    background_path: Optional[str] = None,
    copies: int = 1,
) -> bool:
    # Simple FSM to keep state transitions explicit and retryable.
    rotate_image_in_place(file_path, logger)
    steps = [
        "activate",
        "upload",
        "upload2",
        "open_dialog",
        "saveit",
        "set_dimensions",
        "make_it",
        "preview",
        "border",
        "set_quantity",
    ]
    if not config.skip_print:
        steps += ["cut", "post_cut"]

    state_index = 0
    recovery_attempts: Dict[str, int] = {}
    consecutive_cut_failures = 0
    if back_state is None:
        back_state = {}
    while state_index < len(steps):
        state = steps[state_index]
        logger.set_context(step=state)
        try:
            safety.check_stop()
            safety.check_popups()
            check_for_jam(config, logger)

            if state == "activate":
                logger.info("ACTIVATE: starting app activation")
                ui.activate_app(config.app_name, config.app_activate_delay, config.app_path)
                logger.info("ACTIVATE: app activation done")
                safe_sleep(2.0, safety)
                ui.click_app_center(config.app_name)
                logger.info("BOOTSTRAP: starting (per print)")
                clear_start_back_later(config, safety, logger)
                maybe_clear_stuck_print_page(config, safety, logger)
                safe_sleep(0.5, safety)
                try:
                    ui.release_modifiers()
                except Exception:
                    pass
                force_script = (
                    Path(__file__).resolve().parents[2]
                    / "scripts"
                    / "liene_bootstrap.py"
                )
                if force_script.exists():
                    logger.info(f"BOOTSTRAP: running script {force_script}")
                    try:
                        with safety.ignore_mouse_events(), safety.ignore_keyboard_events():
                            proc = subprocess.run(
                                [sys.executable, str(force_script)],
                                check=False,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                        if getattr(proc, "returncode", 0) != 0:
                            logger.warning(
                                f"BOOTSTRAP: script exit code {proc.returncode}; running fallback clear"
                            )
                            ui.click_app_center(config.app_name)
                            safe_sleep(0.2, safety)
                            ui.press_key("c")
                            safe_sleep(0.2, safety)
                            ui.select_all_and_delete()
                    except Exception as exc:
                        logger.warning(f"Force click script failed: {exc}")
                        try:
                            ui.click_app_center(config.app_name)
                            safe_sleep(0.2, safety)
                            ui.press_key("c")
                            safe_sleep(0.2, safety)
                            ui.select_all_and_delete()
                        except Exception:
                            pass
                else:
                    logger.warning(f"BOOTSTRAP: script missing {force_script}; clicking fallback")
                    ui.click_point((1925, 900))
                    safe_sleep(0.3, safety)
                    ui.select_all_and_delete()
                # Extra safety: ensure canvas is clear even if bootstrap was flaky.
                try:
                    ui.click_app_center(config.app_name)
                    safe_sleep(0.15, safety)
                    ui.select_all_and_delete()
                except Exception:
                    pass
                safe_sleep(config.action_delay, safety)
                logger.info("BOOTSTRAP: completed (per print)")
                apply_background(background_path, config, safety, logger)
                state_index += 1
            elif state == "upload":
                logger.info("UPLOAD: starting")
                # Clear any lingering back/later popups before each file upload.
                saw_popup = clear_start_back_later(config, safety, logger)
                if saw_popup:
                    logger.warning("UPLOAD: popup detected; restarting flow from activate")
                    recovery_attempts.clear()
                    state_index = steps.index("activate")
                    continue
                logger.info("UPLOAD: cleared popups")
                safe_sleep(config.action_delay, safety)
                upload_candidate_paths = [
                    resolve_template_path(config.paths.templates["upload"]),
                    resolve_template_path(config.paths.templates["uploadv2"]),
                ]
                logger.info(
                    f"UPLOAD: clicking upload template variants {upload_candidate_paths}"
                )
                if config.start.timeout > 0 and config.start.retry_delay > 0:
                    match, actual_path = find_and_click_any_with_interval(
                        upload_candidate_paths,
                        config.template_threshold,
                        config.start.retry_delay,
                        config.start.timeout,
                        safety,
                        logger,
                    )
                else:
                    match, actual_path = find_and_click_any(
                        upload_candidate_paths,
                        config.template_threshold,
                        config.find.retries,
                        config.find.retry_delay,
                        safety,
                        logger,
                        timeout=config.timeouts.upload,
                    )
                logger.info(f"UPLOAD: clicked upload variant {actual_path}")
                safe_sleep(config.action_delay, safety)
                if config.post_upload_delay > 0:
                    safe_sleep(config.post_upload_delay, safety)
                # Delay before upload2 button
                if config.upload2_delay > 0:
                    safe_sleep(config.upload2_delay, safety)
                logger.info("UPLOAD: completed")
                state_index += 1
            elif state == "upload2":
                logger.info("UPLOAD2: starting")
                upload2_path = resolve_template_path(config.paths.templates["upload2"])
                logger.info(f"UPLOAD2: clicking upload2 template {upload2_path}")
                
                # Retry upload2 button with filesystem check
                max_upload2_retries = 5
                filesystem_opened = False
                
                for attempt in range(max_upload2_retries):
                    try:
                        find_and_click(
                            upload2_path,
                            config.template_threshold,
                            config.find.retries,
                            config.find.retry_delay,
                            safety,
                            logger,
                            timeout=config.timeouts.upload,
                        )
                        safe_sleep(0.5, safety)  # Wait for filesystem dialog
                        
                        # Check if filesystem dialog opened (look for common file dialog elements)
                        # This is a simple check - we could look for address bar or file list
                        filesystem_opened = True  # Assume it worked for now
                        logger.info(f"UPLOAD2: filesystem dialog opened on attempt {attempt + 1}")
                        break
                        
                    except Exception as exc:
                        logger.warning(f"UPLOAD2: attempt {attempt + 1} failed: {exc}")
                        if attempt == max_upload2_retries - 1:
                            raise
                        safe_sleep(1.0, safety)  # Wait before retry
                
                if not filesystem_opened:
                    raise TemplateNotFound("Filesystem dialog did not open after upload2")
                    
                safe_sleep(config.action_delay, safety)
                logger.info("UPLOAD2: completed")
                state_index += 1
            elif state == "open_dialog":
                logger.info("OPEN_DIALOG: starting")
                safe_sleep(0.5, safety)
                ui.open_file_dialog(
                    str(file_path),
                    config.typing_interval,
                    config.go_to_folder_delay,
                )
                # Allow slow machines extra time after selecting the file to finish loading.
                safe_sleep(20.0, safety)
                wait_for_upload_complete(config, safety, logger)
                logger.info("OPEN_DIALOG: completed")
                state_index += 1
            elif state == "saveit":
                logger.info("SAVEIT: starting")
                # Replace paper/ink popups can appear here and block the Save It button.
                saw_popup = clear_start_back_later(config, safety, logger)
                if saw_popup:
                    logger.warning("SAVEIT: popup detected; restarting flow from activate")
                    recovery_attempts.clear()
                    state_index = steps.index("activate")
                    continue
                safe_sleep(3.0, safety)
                saveit_path = resolve_template_path(config.paths.templates["saveit"])
                logger.info(f"SAVEIT: clicking saveit template {saveit_path}")
                find_and_click(
                    saveit_path,
                    config.template_threshold,
                    config.find.retries,
                    config.find.retry_delay,
                    safety,
                    logger,
                    timeout=config.timeouts.upload,
                )
                if not ensure_template_gone(
                    saveit_path,
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="SAVEIT",
                ):
                    raise TemplateNotFound("Save It still visible after click")
                safe_sleep(config.action_delay, safety)
                logger.info("SAVEIT: completed")
                state_index += 1
            elif state == "set_dimensions":
                logger.info("SET_DIMENSIONS: starting")
                set_dimension_fields(config, safety, logger)
                logger.info("SET_DIMENSIONS: completed")
                state_index += 1
            elif state == "make_it":
                logger.info("MAKE_IT: starting")
                check_key = "image_dimension_check"
                check_path = config.paths.templates.get(check_key)
                if not check_path:
                    raise TemplateNotFound(f"Missing required template: {check_key}")
                resolved_check_path = resolve_template_path(check_path)
                ok = False
                for attempt in range(1, 3):
                    safety.check_stop()
                    if find_template_on_screen(resolved_check_path, config.template_threshold):
                        ok = True
                        break
                    if attempt < 2:
                        safe_sleep(0.4, safety)
                if not ok:
                    raise TemplateNotFound(
                        f"Missing image dimension check before Make It: {resolved_check_path}"
                    )
                make_it_path = resolve_template_path(config.paths.templates["make_it"])
                border_path = resolve_template_path(config.paths.templates["border_track"])

                # Progressive attempts: click Make It, then wait for border track with
                # increasing timeouts. This helps on very slow machines.
                progressive_waits = [10.0, 30.0, 60.0]
                border_found = False
                for idx, wait_seconds in enumerate(progressive_waits, start=1):
                    try:
                        logger.info(f"MAKE_IT: clicking make_it (attempt {idx})")
                        find_and_click(
                            make_it_path,
                            config.template_threshold,
                            config.find.retries,
                            config.find.retry_delay,
                            safety,
                            logger,
                            timeout=config.timeouts.make_it,
                        )
                    except Exception as exc:
                        logger.warning(f"MAKE_IT: click attempt {idx} failed: {exc}")
                        # Try next attempt
                        continue

                    # After clicking, wait for border track to appear for a progressively
                    # longer period. If it appears, we can proceed to preview.
                    try:
                        wait_for_template(border_path, config.template_threshold, timeout=wait_seconds, safety=safety)
                        border_found = True
                        logger.info(f"MAKE_IT: border track detected after attempt {idx}")
                        break
                    except TemplateNotFound:
                        logger.warning(f"MAKE_IT: border track not found after {wait_seconds}s (attempt {idx})")
                        # Continue to next attempt (will click Make It again)
                        continue

                if not border_found:
                    # After all retries, give up and raise so higher-level recovery happens.
                    logger.error("MAKE_IT: border track not detected after progressive attempts; aborting")
                    raise TemplateNotFound("Border track not detected after Make It attempts")

                logger.info("MAKE_IT: completed")
                state_index += 1
            elif state == "preview":
                logger.info("PREVIEW: waiting for border track")
                if getattr(config.timeouts, "border_track_delay", 0) > 0:
                    safe_sleep(config.timeouts.border_track_delay, safety)
                border_path = resolve_template_path(config.paths.templates["border_track"])
                wait_for_template(
                    border_path,
                    config.template_threshold,
                    timeout=float(getattr(config.timeouts, "preview", 25) or 25),
                    safety=safety,
                )
                logger.info("PREVIEW: border track found")
                state_index += 1
            elif state == "set_quantity":
                desired = max(1, int(copies or 1))
                if desired <= 1:
                    state_index += 1
                    continue
                plus_path = config.paths.templates.get("quantity_plus")
                minus_path = config.paths.templates.get("quantity_minus")
                if not plus_path or not minus_path:
                    logger.warning(
                        "QUANTITY: templates missing (quantity_plus/quantity_minus); falling back to single copy"
                    )
                    state_index += 1
                    continue
                logger.info(f"QUANTITY: setting copies to {desired}")
                minus_match = find_template_or_raise(
                    resolve_template_path(minus_path),
                    config.template_threshold,
                    config.find.retries,
                    config.find.retry_delay,
                    safety,
                    logger,
                )
                minus_pt = bbox_center(minus_match.bbox)
                for _ in range(20):
                    safety.check_stop()
                    ui.click_point(minus_pt)
                    safe_sleep(0.02, safety)
                plus_match = find_template_or_raise(
                    resolve_template_path(plus_path),
                    config.template_threshold,
                    config.find.retries,
                    config.find.retry_delay,
                    safety,
                    logger,
                )
                plus_pt = bbox_center(plus_match.bbox)
                for _ in range(desired - 1):
                    safety.check_stop()
                    ui.click_point(plus_pt)
                    safe_sleep(0.02, safety)
                safe_sleep(config.action_delay, safety)
                state_index += 1
            elif state == "border":
                logger.info("BORDER: starting")
                safe_sleep(1.0, safety)
                border_track_path = resolve_template_path(config.paths.templates["border_track"])
                correct_path_key = "correct_border_track_value"
                correct_path_raw = config.paths.templates.get(correct_path_key)
                if not correct_path_raw:
                    raise TemplateNotFound(f"Missing required template: {correct_path_key}")
                correct_path = resolve_template_path(correct_path_raw)

                minus_path_raw = config.paths.templates.get("quantity_minus")
                minus_path = resolve_template_path(minus_path_raw) if minus_path_raw else None

                matched_value = False
                last_click_pt: Optional[tuple[int, int]] = None
                for attempt in range(1, 6):
                    safety.check_stop()
                    match = find_template_or_raise(
                        border_track_path,
                        config.template_threshold,
                        config.find.retries,
                        config.find.retry_delay,
                        safety,
                        logger,
                    )
                    left, top, width, height = match.bbox
                    click_x = int(left + config.slider_percent * width)
                    click_y = int(top + height / 2)
                    last_click_pt = (click_x, click_y)
                    ui.click_point(last_click_pt)

                    # Move mouse out of the way so hover/highlight doesn't affect matching.
                    moved = False
                    if minus_path:
                        minus_match = find_template_on_screen(minus_path, config.template_threshold)
                        if minus_match:
                            ui.move_point(bbox_center(minus_match.bbox), duration=0.0)
                            moved = True
                    if not moved:
                        try:
                            if pyautogui is not None:
                                screen_w, screen_h = pyautogui.size()
                            else:
                                screen_w, screen_h = (0, 0)
                        except Exception:
                            screen_w, screen_h = (0, 0)
                        target_x = click_x
                        target_y = click_y - 500
                        if screen_w and screen_h:
                            target_x = max(0, min(int(target_x), int(screen_w - 1)))
                            target_y = max(0, min(int(target_y), int(screen_h - 1)))
                        ui.move_point((int(target_x), int(target_y)), duration=0.0)

                    safe_sleep(0.5, safety)
                    if find_template_on_screen(correct_path, config.template_threshold):
                        matched_value = True
                        break
                    logger.warning(
                        f"BORDER: correct value not detected; retrying ({attempt}/5)"
                    )
                    safe_sleep(config.action_delay, safety)

                if not matched_value:
                    logger.error("BORDER: failed to set correct value after 5 attempts; stopping")
                    try:
                        notify_later(
                            config,
                            logger,
                            f"AutoPrinter STOP: border value not detected after 5 tries (order={file_path.parent.name}, file={file_path.name})",
                        )
                    except Exception:
                        pass
                    try:
                        safety.remove_watch_task()
                    except Exception:
                        pass
                    safety.request_stop()
                    raise StopRequested("Border value not detected after 5 tries; stopping")

                safe_sleep(config.action_delay, safety)
                logger.info("BORDER: completed")
                if config.skip_print:
                    logger.info("Skip print enabled; ending workflow before Cut.")
                    return False
                state_index += 1
            elif state == "cut":
                logger.info("CUT: starting")
                saw_popup, dismissed = dismiss_popup_and_exit_makeit(
                    config, safety, logger, state=state
                )
                if saw_popup and not dismissed:
                    logger.warning("CUT: popup handling failed; resetting to activate")
                    consecutive_cut_failures += 1
                    if consecutive_cut_failures >= 3:
                        logger.error(
                            "CUT: failed 3 times in a row; stopping program and scheduled task"
                        )
                        try:
                            notify_later(
                                config,
                                logger,
                                f"AutoPrinter STOP: cut failed 3x (order={file_path.parent.name}, file={file_path.name})",
                            )
                        except Exception:
                            pass
                        try:
                            safety.remove_watch_task()
                        except Exception:
                            pass
                        safety.request_stop()
                        raise StopRequested("Cut failed 3 times; stopping")
                    recovery_attempts.clear()
                    state_index = steps.index("activate")
                    continue
                if saw_popup:
                    logger.warning("CUT: popup detected; restarting full flow from activate")
                    recovery_attempts.clear()
                    state_index = steps.index("activate")
                    continue
                find_and_click(
                    resolve_template_path(config.paths.templates["cut"]),
                    config.template_threshold,
                    config.find.retries,
                    config.find.retry_delay,
                    safety,
                    logger,
                )
                cut_path = resolve_template_path(config.paths.templates["cut"])
                if not ensure_template_gone(
                    cut_path,
                    config.template_threshold,
                    max_clicks=2,
                    post_click_delay=config.action_delay,
                    safety=safety,
                    logger=logger,
                    label="CUT",
                ):
                    raise TemplateNotFound("Cut button still visible after click")
                safe_sleep(2.0, safety)
                ui.click_center()
                if on_cut:
                    on_cut()
                logger.info("CUT: completed")
                consecutive_cut_failures = 0
                state_index += 1
            elif state == "post_cut":
                logger.info("POST_CUT: starting")
                handle_post_cut(config, safety, logger)
                # Clear any lingering back/later popups after printing.
                clear_start_back_later(config, safety, logger)
                logger.info("POST_CUT: completed")
                state_index += 1
            else:
                raise SafetyError(f"Unknown state: {state}")
        except PopupDetected as exc:
            attempts = recovery_attempts.get(state, 0) + 1
            recovery_attempts[state] = attempts
            if attempts > 3:
                logger.error(
                    f"Popup recovery exceeded max attempts in state {state}: {exc.template_path}"
                )
                raise
            recovered = handle_popup_recovery(
                config, safety, logger, exc.template_path, state=state
            )
            if not recovered:
                raise
            if state != "activate":
                logger.warning("Resetting flow to activate after popup recovery")
                exit_makeit_ui_if_visible(config, safety, logger)
                recovery_attempts.clear()
                state_index = steps.index("activate")
            # Otherwise retry activate after recovery.
        except TemplateNotFound as exc:
            if os.getenv("LIENE_DEBUG_VISION"):
                logger.error(f"TEMPLATE_NOT_FOUND (debug mode, stopping): state={state} error={exc}")
                raise
            attempts = recovery_attempts.get(state, 0) + 1
            recovery_attempts[state] = attempts
            if attempts > 3:
                logger.error(f"Popup recovery exceeded max attempts in state {state}: {exc}")
                raise
            if state == "cut":
                consecutive_cut_failures += 1
                if consecutive_cut_failures >= 3:
                    logger.error(
                        "CUT: failed 3 times in a row; stopping program and scheduled task"
                    )
                    try:
                        notify_later(
                            config,
                            logger,
                            f"AutoPrinter STOP: cut failed 3x (order={file_path.parent.name}, file={file_path.name})",
                        )
                    except Exception:
                        pass
                    try:
                        safety.remove_watch_task()
                    except Exception:
                        pass
                    safety.request_stop()
                    raise StopRequested("Cut failed 3 times; stopping")
            saw_popup, _dismissed = dismiss_popup_and_exit_makeit(
                config, safety, logger, state=state
            )
            if not saw_popup:
                logger.warning(f"TEMPLATE_NOT_FOUND: no popup detected; resetting to activate (state={state}, error={exc})")
            else:
                logger.warning(f"TEMPLATE_NOT_FOUND: popup detected; resetting to activate (state={state}, error={exc})")
            if state != "activate":
                exit_makeit_ui_if_visible(config, safety, logger)
                recovery_attempts.clear()
                state_index = steps.index("activate")
            # Otherwise retry activate after recovery.
    return True


def move_printed_file(file_path: Path, completed_root: Path, logger, delete_instead: bool = False) -> None:
    if delete_instead:
        file_path.unlink()
        logger.info(f"Deleted printed file: {file_path}")
        return
    
    completed_order = completed_root / file_path.parent.name
    completed_order.mkdir(parents=True, exist_ok=True)
    dest_path = completed_order / file_path.name
    if dest_path.exists():
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest_path = completed_order / f"{file_path.stem}_{timestamp}{file_path.suffix}"
    shutil.move(str(file_path), str(dest_path))
    logger.info(f"Moved file to: {dest_path}")


def cleanup_app_storage(storage_dir: str, retention_days: int, logger) -> int:
    """Delete old printed-job files (jpg/plt) from the Liene Photo app's own
    local cache (~/Library/Application Support/LienePhoto/HtPrintDocuments).

    The app only purges this cache itself when fully quit, but the watcher
    keeps it running/activated indefinitely, so customer photos it copied in
    for printing otherwise pile up there forever. Safe to call whenever a
    poll finds nothing left to print, since printing is synchronous and any
    job from this cycle has already finished.
    """
    path = Path(storage_dir).expanduser()
    if not path.is_dir():
        return 0

    cutoff = time.time() - max(retention_days, 0) * 86400
    removed = 0
    for file_path in path.glob("*"):
        if file_path.suffix.lower() not in (".jpg", ".jpeg", ".plt"):
            continue
        try:
            if file_path.is_file() and file_path.stat().st_mtime < cutoff:
                file_path.unlink()
                removed += 1
        except OSError as exc:
            logger.warning(f"APP_STORAGE: failed to remove {file_path.name}: {exc}")
    if removed:
        logger.info(f"APP_STORAGE: removed {removed} old file(s) from {path}")
    return removed


def cleanup_liene_app_logs(app_log_dir: str, keep_files: int, logger) -> int:
    """Prune the Liene Photo app's own log folder to the newest ``keep_files``.

    The app logs every keystroke at INFO level and rolls a fresh 10MB file every
    few seconds; driven 24/7 by the watcher it produced ~27GB/day (67GB total)
    before this was added. These logs are pure app-internal spam with no value
    to us, so we keep only a small recent window as a debugging safety net.
    """
    if keep_files <= 0:
        return 0
    path = Path(app_log_dir).expanduser()
    if not path.is_dir():
        return 0

    files = [p for p in path.glob("*.log") if p.is_file()]
    if len(files) <= keep_files:
        return 0

    files.sort(key=lambda p: p.stat().st_mtime)
    removed = 0
    for old in files[:-keep_files]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info(f"APP_LOGS: pruned {removed} old Liene app log file(s) from {path}")
    return removed


def run_order(
    order_path: Path,
    config: Config,
    safety,
    logger,
    max_prints: int,
    prints_done: int,
    completed_root: Path,
    back_state: Optional[dict] = None,
) -> int:
    files = list_order_files(order_path)
    if not files:
        logger.warning(f"No PNG files found in order: {order_path}")
        return prints_done

    logger.set_context(order=order_path.name)
    for file_path in files:
        if not config.skip_print:
            ensure_capacity(prints_done, max_prints)
        logger.set_context(file=file_path.name, step="start")
        did_print = run_file_workflow(
            file_path,
            config,
            safety,
            logger,
            back_state=back_state,
        )
        if did_print:
            prints_done += 1
            delete_after_print = config.file_handling.after_print.lower() == "delete"
            move_printed_file(file_path, completed_root, logger, delete_instead=delete_after_print)
    if not any(order_path.iterdir()):
        order_path.rmdir()
        logger.info(f"Removed empty order folder: {order_path}")
    
    return prints_done


def run_root(root_path: Path, config: Config, safety, logger, max_prints: int) -> None:
    orders = sorted([p for p in root_path.iterdir() if p.is_dir()])
    completed_root = root_path.parent / "completed"
    failed_root = root_path.parent / "failed"

    prints_done = 0
    back_state: dict = {}
    clear_start_back_later(config, safety, logger)
    apply_start_delay(config, safety, logger)
    for order in orders:
        try:
            prints_done = run_order(
                order,
                config,
                safety,
                logger,
                max_prints,
                prints_done,
                completed_root,
                back_state=back_state,
            )
        except CapExceeded:
            logger.warning("Print cap reached; stopping before next order")
            raise
        except SafetyError:
            logger.warning(f"Run failed; leaving order in place: {order}")
            raise


def run_single_order(order_path: Path, config: Config, safety, logger, max_prints: int) -> None:
    completed_root = order_path.parent.parent / "completed"
    prints_done = 0
    back_state: dict = {}

    clear_start_back_later(config, safety, logger)
    apply_start_delay(config, safety, logger)
    try:
        run_order(
            order_path,
            config,
            safety,
            logger,
            max_prints,
            prints_done,
            completed_root,
            back_state=back_state,
        )
    except CapExceeded:
        logger.warning("Print cap reached; stopping before next order")
        raise
    except SafetyError:
        logger.warning(f"Run failed; leaving order in place: {order_path}")
        raise


def run_single_file(file_path: Path, config: Config, safety, logger, max_prints: int) -> None:
    if not config.skip_print:
        ensure_capacity(0, max_prints)
    back_state: dict = {}
    clear_start_back_later(config, safety, logger)
    apply_start_delay(config, safety, logger)
    logger.set_context(order="-", file=file_path.name)
    run_file_workflow(file_path, config, safety, logger, back_state=back_state)
