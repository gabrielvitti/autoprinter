from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

APP_NAME = "Liene Photo 2"
APP_PROCESS_NAMES = ("Liene Photo 2", "Liene Photo")
APP_BUNDLE_ID = "com.hannto.photomacos"
APP_PATH = Path("/Applications/Liene Photo 2.app")
APP_SCREENSHOTS_DIR = Path(__file__).resolve().parent / "app_screenshots"
APP_LOG_DIR = Path(
    "~/Library/Containers/com.hannto.photomacos/Data/Library/Logs/com.hannto.photomacos"
).expanduser()

ERROR_CODE_MESSAGES = {
    5401: "Out of paper",
    5306: "Paper tray not inserted",
    8101: "Out of ink / ribbon",
    8006: "Device rejected the job",
    2001: "USB runtime error",
    -1101: "Printer connect task already running",
    -1: "Device status transport failed",
}
SUPPLY_ERROR_CODES = {5401, 5306, 8101}

ERROR_CODE_RE = re.compile(r"(?:errorCode|error-code|nativeCode|code)\s*[:=]\s*(-?\d+)")
DEVICE_STATUS_RE = re.compile(r'op=getDeviceStatus .* json=(\{.*\})')
JOB_INFO_RE = re.compile(r'op=getJobInfo .* json=(\{.*\})')


@dataclass
class QueueStateCounts:
    pending: int = 0
    processing: int = 0
    failed: int = 0
    other: int = 0


@dataclass
class RefreshResult:
    success: bool
    actions: list[str] = field(default_factory=list)
    details: str = ""


@dataclass
class DeviceStatusSnapshot:
    printer_state: Optional[int] = None
    printer_sub_state: Optional[int] = None
    alerts_raw: str = ""

    def alert_codes(self) -> list[int]:
        return [code for part in self.alerts_raw.split(":") if (code := _parse_int(part))]


@dataclass
class JobInfoSnapshot:
    job_id: Optional[int] = None
    job_state: Optional[int] = None
    job_sub_state: Optional[int] = None
    job_state_reason: Optional[int] = None


@dataclass
class LogCursor:
    log_dir: Path = APP_LOG_DIR
    max_history: int = 400
    path: Optional[Path] = None
    offset: int = 0
    history: list[str] = field(default_factory=list)

    def prime(self) -> None:
        path = latest_log_path(self.log_dir)
        self.path = path
        self.history = read_recent_log_lines(self.max_history, self.log_dir)
        self.offset = 0 if path is None else path.stat().st_size

    def read_new_lines(self) -> list[str]:
        path = latest_log_path(self.log_dir)
        if path is None:
            return []
        if self.path != path:
            self.path = path
            self.offset = 0

        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                fh.seek(self.offset)
                data = fh.read()
                self.offset = fh.tell()
        except OSError:
            return []

        lines = [line for line in data.splitlines() if line.strip()]
        if lines:
            self.history.extend(lines)
            if len(self.history) > self.max_history:
                self.history = self.history[-self.max_history :]
        return lines

    def recent_lines(self, limit: int = 200) -> list[str]:
        if limit <= 0:
            return []
        return self.history[-limit:]


def latest_log_path(log_dir: Path = APP_LOG_DIR) -> Optional[Path]:
    try:
        candidates = sorted(log_dir.glob("liene_photo_pc_*.log"))
    except OSError:
        return None
    return candidates[-1] if candidates else None


def read_recent_log_lines(limit: int = 200, log_dir: Path = APP_LOG_DIR) -> list[str]:
    path = latest_log_path(log_dir)
    if path is None:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    lines = [line for line in text.splitlines() if line.strip()]
    if limit <= 0:
        return lines
    return lines[-limit:]


def count_job_states(rows: Iterable[tuple[int, str]]) -> QueueStateCounts:
    counts = QueueStateCounts()
    for _rowid, info_json in rows:
        try:
            info = json.loads(info_json)
        except (TypeError, json.JSONDecodeError):
            counts.other += 1
            continue
        state = info.get("jobState")
        if state == 1:
            counts.pending += 1
        elif state == 2:
            counts.processing += 1
        elif state == 5:
            counts.failed += 1
        else:
            counts.other += 1
    return counts


def _parse_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_device_status(line: str) -> Optional[DeviceStatusSnapshot]:
    match = DEVICE_STATUS_RE.search(line)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    result = payload.get("result")
    if not isinstance(result, list) or len(result) < 3:
        return None
    return DeviceStatusSnapshot(
        printer_state=_parse_int(result[0]),
        printer_sub_state=_parse_int(result[1]),
        alerts_raw=str(result[2] or ""),
    )


def latest_device_status(log_lines: Iterable[str]) -> Optional[DeviceStatusSnapshot]:
    for line in reversed(list(log_lines)):
        if (status := parse_device_status(line)) is not None:
            return status
    return None


def latest_job_info(log_lines: Iterable[str]) -> Optional[JobInfoSnapshot]:
    for line in reversed(list(log_lines)):
        match = JOB_INFO_RE.search(line)
        if not match:
            continue
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        result = payload.get("result")
        if not isinstance(result, list) or not result or not isinstance(result[0], dict):
            continue
        item = result[0]
        return JobInfoSnapshot(
            job_id=_parse_int(item.get("job-id")),
            job_state=_parse_int(item.get("job-state")),
            job_sub_state=_parse_int(item.get("job-sub-state")),
            job_state_reason=_parse_int(item.get("job-state-reason")),
        )
    return None


def device_alert_codes(log_lines: Iterable[str]) -> list[int]:
    status = latest_device_status(log_lines)
    return status.alert_codes() if status else []


def printer_is_in_fail_state(log_lines: Iterable[str]) -> bool:
    status = latest_device_status(log_lines)
    if status and any(code in SUPPLY_ERROR_CODES for code in device_alert_codes(log_lines)):
        return True
    if status and status.printer_state not in {None, 20}:
        return True
    job = latest_job_info(log_lines)
    return bool(job and job.job_state == 5)


def reason_from_screen_text(text: str) -> Optional[str]:
    raw = str(text or "").lower()
    if not raw.strip():
        return None
    has_ink = "ink" in raw or "ribbon" in raw
    has_paper = "paper" in raw or "tray" in raw
    if has_ink and has_paper:
        return "Ink and paper need replacing"
    if has_ink:
        return "Replace ink"
    if has_paper:
        return "Replace paper"
    return None


def read_screen_text(tesseract_path: str = "") -> str:
    try:
        import pyautogui
    except Exception:
        return ""

    try:
        import pytesseract
    except Exception:
        return ""

    resolved_tesseract = shutil.which("tesseract")
    if not resolved_tesseract:
        candidate = Path(tesseract_path).expanduser() if tesseract_path else None
        if candidate and candidate.exists():
            pytesseract.pytesseract.tesseract_cmd = str(candidate)
        else:
            return ""
    try:
        image = pyautogui.screenshot()
        return pytesseract.image_to_string(image.convert("L"))
    except Exception:
        return ""


def describe_failure_reason(
    log_lines: Iterable[str],
    *,
    tesseract_path: str = "",
) -> str:
    recent = list(log_lines)
    for code in reversed(device_alert_codes(recent)):
        message = ERROR_CODE_MESSAGES.get(code)
        if message:
            return f"{message} (code {code})"
    job = latest_job_info(recent)
    if job and job.job_state == 5 and job.job_state_reason is not None:
        message = ERROR_CODE_MESSAGES.get(job.job_state_reason)
        if message:
            return f"{message} (code {job.job_state_reason})"
    for line in reversed(recent):
        for match in ERROR_CODE_RE.finditer(line):
            code = int(match.group(1))
            message = ERROR_CODE_MESSAGES.get(code)
            if message:
                return f"{message} (code {code})"
        lowered = line.lower()
        if "usb device is not connected" in lowered:
            return "USB device is not connected"
        if "command transport failed" in lowered:
            return "Device status transport failed"
    screen_reason = reason_from_screen_text(read_screen_text(tesseract_path=tesseract_path))
    if screen_reason:
        return screen_reason
    return "Unknown error"


def describe_supply_issue(
    log_lines: Iterable[str],
    *,
    tesseract_path: str = "",
) -> Optional[str]:
    recent = list(log_lines)
    for code in reversed(device_alert_codes(recent)):
        if code in SUPPLY_ERROR_CODES:
            return f"{ERROR_CODE_MESSAGES[code]} (code {code})"
    for line in reversed(recent):
        for match in ERROR_CODE_RE.finditer(line):
            code = int(match.group(1))
            if code in SUPPLY_ERROR_CODES:
                return f"{ERROR_CODE_MESSAGES[code]} (code {code})"
        lowered = line.lower()
        if "error_ribbon_empty_title" in lowered:
            return "Out of ink / ribbon (code 8101)"
        if "paper_empty_txt" in lowered:
            return "Out of paper (code 5401)"
        if "error_no_tray_title" in lowered:
            return "Paper tray not inserted (code 5306)"
    return None


def is_app_running(bundle_id: str = APP_BUNDLE_ID) -> bool:
    proc = subprocess.run(
        ["osascript", "-e", f'application id "{bundle_id}" is running'],
        text=True,
        capture_output=True,
    )
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def is_app_frontmost(process_names: Iterable[str] = APP_PROCESS_NAMES) -> Optional[bool]:
    proc = subprocess.run(
        [
            "osascript",
            "-e",
            'tell application "System Events" to get name of first application process whose frontmost is true',
        ],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    frontmost_name = proc.stdout.strip()
    if not frontmost_name:
        return None
    return frontmost_name in set(process_names)


def activate_app(app_name: str = APP_NAME, bundle_id: str = APP_BUNDLE_ID) -> None:
    script = f'tell application id "{bundle_id}" to activate'
    proc = subprocess.run(["osascript", "-e", script], text=True, capture_output=True)
    if proc.returncode != 0:
        fallback = subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to activate'],
            text=True,
            capture_output=True,
        )
        if fallback.returncode != 0:
            detail = fallback.stderr.strip() or proc.stderr.strip() or "failed to activate app"
            raise RuntimeError(detail)


def quit_app(app_name: str = APP_NAME, bundle_id: str = APP_BUNDLE_ID) -> None:
    script = f'tell application id "{bundle_id}" to quit'
    proc = subprocess.run(["osascript", "-e", script], text=True, capture_output=True)
    if proc.returncode != 0:
        fallback = subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to quit'],
            text=True,
            capture_output=True,
        )
        if fallback.returncode != 0:
            detail = fallback.stderr.strip() or proc.stderr.strip() or "failed to quit app"
            raise RuntimeError(detail)


def ensure_app_open_and_foreground(
    *,
    app_name: str = APP_NAME,
    bundle_id: str = APP_BUNDLE_ID,
    app_path: Path = APP_PATH,
    process_names: Iterable[str] = APP_PROCESS_NAMES,
    startup_timeout: float = 15.0,
    poll: float = 0.5,
) -> None:
    import time

    if not is_app_running(bundle_id=bundle_id):
        target = str(app_path) if app_path.exists() else app_name
        proc = subprocess.run(["open", "-a", target], text=True, capture_output=True)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or "failed to open app"
            raise RuntimeError(detail)

    deadline = time.time() + startup_timeout
    while time.time() < deadline:
        activate_app(app_name=app_name, bundle_id=bundle_id)
        time.sleep(max(0.2, poll))
        if not is_app_running(bundle_id=bundle_id):
            continue
        frontmost = is_app_frontmost(process_names=process_names)
        if frontmost is None or frontmost:
            return
    raise RuntimeError(f"{app_name} did not reach the foreground within {startup_timeout:.1f}s")


def restart_app_to_foreground(
    *,
    app_name: str = APP_NAME,
    bundle_id: str = APP_BUNDLE_ID,
    app_path: Path = APP_PATH,
    process_names: Iterable[str] = APP_PROCESS_NAMES,
    quit_timeout: float = 10.0,
    startup_timeout: float = 15.0,
    poll: float = 0.5,
) -> None:
    import time

    if is_app_running(bundle_id=bundle_id):
        quit_app(app_name=app_name, bundle_id=bundle_id)
        deadline = time.time() + quit_timeout
        while time.time() < deadline:
            if not is_app_running(bundle_id=bundle_id):
                break
            time.sleep(max(0.2, poll))
        if is_app_running(bundle_id=bundle_id):
            raise RuntimeError(f"{app_name} did not quit within {quit_timeout:.1f}s")

    ensure_app_open_and_foreground(
        app_name=app_name,
        bundle_id=bundle_id,
        app_path=app_path,
        process_names=process_names,
        startup_timeout=startup_timeout,
        poll=poll,
    )


def _ensure_src_on_path() -> None:
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    src_dir = repo_root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))


def _find_template(template_name: str, threshold: float):
    _ensure_src_on_path()
    from liene_bot.vision import find_template_on_screen

    template_path = APP_SCREENSHOTS_DIR / template_name
    if not template_path.exists():
        raise FileNotFoundError(f"Missing template: {template_path}")
    return find_template_on_screen(str(template_path), threshold)


def _click_match(match, click_pause: float) -> None:
    _ensure_src_on_path()
    from liene_bot.ui import click_point, configure_pyautogui
    from liene_bot.vision import bbox_center

    configure_pyautogui(click_pause)
    click_point(bbox_center(match.bbox))


def _run_queue_refresh_click_flow_once(
    *,
    threshold: float,
    click_pause: float,
    step_delay: float,
) -> RefreshResult:
    import time

    actions: list[str] = ["restart_app"]
    restart_app_to_foreground()
    time.sleep(max(0.2, step_delay))

    close_match = _find_template("close_queue.png", threshold)
    if close_match:
        _click_match(close_match, click_pause)
        actions.append("close_queue")
        time.sleep(step_delay)

        open_match = _find_template("open_queue.png", threshold)
        if not open_match:
            return RefreshResult(
                success=False,
                actions=actions,
                details="close_queue clicked but open_queue was not visible afterward",
            )
        _click_match(open_match, click_pause)
        actions.append("open_queue")
    else:
        open_match = _find_template("open_queue.png", threshold)
        if not open_match:
            return RefreshResult(
                success=False,
                actions=actions,
                details="open_queue was not visible",
            )
        _click_match(open_match, click_pause)
        actions.append("open_queue")

    time.sleep(step_delay)
    continue_match = _find_template("continue_printing.png", threshold)
    if not continue_match:
        return RefreshResult(
            success=False,
            actions=actions,
            details="continue_printing was not visible",
        )
    _click_match(continue_match, click_pause)
    actions.append("continue_printing")

    time.sleep(step_delay)
    final_close = _find_template("close_queue.png", threshold)
    if not final_close:
        return RefreshResult(
            success=False,
            actions=actions,
            details="continue_printing clicked but close_queue was not visible afterward",
        )
    _click_match(final_close, click_pause)
    actions.append("close_queue")
    return RefreshResult(success=True, actions=actions, details=" -> ".join(actions))


def run_queue_refresh_click_flow(
    *,
    threshold: float = 0.88,
    click_pause: float = 0.1,
    step_delay: float = 0.6,
    restart_on_missing_continue: bool = True,
) -> RefreshResult:
    result = _run_queue_refresh_click_flow_once(
        threshold=threshold,
        click_pause=click_pause,
        step_delay=step_delay,
    )
    if result.success or not restart_on_missing_continue:
        return result
    if "continue_printing was not visible" not in result.details:
        return result

    retry = _run_queue_refresh_click_flow_once(
        threshold=threshold,
        click_pause=click_pause,
        step_delay=step_delay,
    )
    retry.actions = [*result.actions, *retry.actions]
    if retry.success:
        retry.details = "restarted app after missing continue_printing; " + retry.details
    else:
        retry.details = (
            "restarted app after missing continue_printing, but retry still failed: "
            + retry.details
        )
    return retry
