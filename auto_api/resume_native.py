#!/usr/bin/env python3
"""Call the Liene app's OWN native device SDK directly to resume a stuck/standby
printer -- no UI, no mouse click, no screenshot automation.

Reverse-engineered this session from the app's bundled
`libdevice_sdk.dylib` (Contents/Frameworks/, universal x86_64+arm64,
NOT stripped -- full C++ symbol table intact). That library exports a plain
C API (`nm -g`):

    device_sdk_get_instance()                 -> DeviceSDK*  (process-local singleton)
    device_sdk_create_instance()               -> DeviceSDK*  (fresh instance)
    device_sdk_destroy_instance(DeviceSDK*)
    device_sdk_connect(DeviceSDK*, uint16 vid, uint16 pid)   -> int (connectDevice(t,t))
    device_sdk_connect_by_serial(DeviceSDK*, const char* sn) -> int (connectDevice(char const*))
    device_sdk_disconnect(DeviceSDK*)
    device_sdk_is_connected(DeviceSDK*)        -> bool
    device_sdk_resume_printer(DeviceSDK*)      -> int   <-- what "Continue printing" calls
    device_sdk_get_auto_off_interval(DeviceSDK*, int*)
    device_sdk_set_auto_off_interval(DeviceSDK*, int)
    ... (get_device_status, get_device_info, create_*_job, send_job_data, etc.)

`DeviceSDK::resumePrinter()` (disassembled @ 0xd648) does exactly this:
    1. Checks `this->connector->connector0 != NULL` and `connector->isOpen()`
       -- if not connected, returns -0xcb (-203) immediately. No UI dialog,
       no click needed -- just this call.
    2. Builds a JSON command via `RawProtocolManager::buildResumePrinterCommand()`
       (method name confirmed via strings: `{"method":"resume-printer","params":{}}`
       wrapped by `ATTProtocolManager::wrapJsonCommand`).
    3. Sends it over the already-open USB connection via
       `DeviceSDK::sendCommandAndWaitResponse(cmd, &response, timeout=0x1388 (5000ms))`.
    4. Logs "[DEVICE] Printer resumed" and returns 0 on success.

So "Continue printing" in the UI is a thin wrapper around exactly this call --
there is nothing UI-side happening besides invoking this same C++ method.

`connectDevice(const char* serial)` (disassembled @ 0x8900) uses a statically
linked libusb (`libusb_init`, `libusb_get_device_list`, `libusb_open`,
`libusb_get_device_descriptor`, matching by serial-number string descriptor)
to open the USB device itself -- same VID:PID we already confirmed via
`system_profiler SPUSBDataType` (vendor 0x302c / product 0x3101, serial
"1121LW62102WQ").

CAUTION: the running Liene Photo app may already hold the USB interface
claimed. In that case `libusb_open`/`libusb_claim_interface` here will simply
fail with an error code (libusb "busy") -- safe, no risk to the device --
and this script will report that plainly. If the app is NOT actively holding
the interface open at the moment we call, this should genuinely resume the
printer out of Standby, with zero clicks.
"""
from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
import sys
from pathlib import Path

DEFAULT_APP_PATH = Path("/Applications/Liene Photo.app")
DEFAULT_DYLIB = DEFAULT_APP_PATH / "Contents/Frameworks/libdevice_sdk.dylib"
SERIAL = "1121LW62102WQ"

# error codes observed directly in the disassembly
ERR_STRINGS = {
    -0xca: "already connected to a device (connectDevice)",
    -0xcb: "not connected / connector not open (resumePrinter precondition)",
}


@dataclass
class ResumeResult:
    dylib: Path
    version: str
    connect_rc: int
    connected: bool
    resume_rc: int | None
    success: bool


def describe(code: int) -> str:
    return ERR_STRINGS.get(code, "unknown/libusb or protocol error code")


def resolve_dylib_path(dylib: Path | None = None) -> Path:
    path = (dylib or DEFAULT_DYLIB).expanduser()
    if path.exists():
        return path
    raise FileNotFoundError(
        f"dylib not found: {path}\n"
        f"(expected stable installed bundle path under {DEFAULT_APP_PATH}; "
        "pass --dylib if your app is installed elsewhere)"
    )


def load_sdk(dylib: Path) -> ctypes.CDLL:
    # libdevice_sdk.dylib is linked against @rpath/liblogger.dylib but carries no
    # rpath entry that resolves outside the app bundle's own dyld context, so a
    # bare CDLL() load fails with "Library not loaded: @rpath/liblogger.dylib".
    # Preloading it explicitly (RTLD_GLOBAL) satisfies the reference.
    logger_dylib = dylib.parent / "liblogger.dylib"
    if logger_dylib.exists():
        ctypes.CDLL(str(logger_dylib), mode=getattr(ctypes, "RTLD_GLOBAL", 0))

    lib = ctypes.CDLL(str(dylib))
    lib.device_sdk_get_instance.restype = ctypes.c_void_p
    lib.device_sdk_create_instance.restype = ctypes.c_void_p
    lib.device_sdk_destroy_instance.argtypes = [ctypes.c_void_p]
    lib.device_sdk_connect_by_serial.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.device_sdk_connect_by_serial.restype = ctypes.c_int
    lib.device_sdk_is_connected.argtypes = [ctypes.c_void_p]
    lib.device_sdk_is_connected.restype = ctypes.c_bool
    lib.device_sdk_resume_printer.argtypes = [ctypes.c_void_p]
    lib.device_sdk_resume_printer.restype = ctypes.c_int
    lib.device_sdk_disconnect.argtypes = [ctypes.c_void_p]
    lib.device_sdk_get_version.restype = ctypes.c_char_p
    return lib


def resume_printer(
    dylib: Path | None = None,
    serial: str = SERIAL,
    use_singleton: bool = False,
) -> ResumeResult:
    dylib_path = resolve_dylib_path(dylib)
    print(f"loading {dylib_path} ...")
    lib = load_sdk(dylib_path)

    ver = lib.device_sdk_get_version()
    version = ver.decode() if ver else "?"
    print(f"device_sdk version: {version}")

    inst = (
        lib.device_sdk_get_instance()
        if use_singleton
        else lib.device_sdk_create_instance()
    )
    if not inst:
        raise RuntimeError("failed to obtain DeviceSDK instance (null pointer)")
    print(f"instance: 0x{inst:x}")

    resume_rc = None
    rc = 0
    connected = False
    try:
        print(f"connecting by serial {serial!r} ...")
        rc = lib.device_sdk_connect_by_serial(inst, serial.encode())
        print(f"  connectDevice() -> {rc}  ({describe(rc)})")

        connected = lib.device_sdk_is_connected(inst)
        print(f"  is_connected() -> {connected}")

        if rc == 0 or connected:
            print("calling resume_printer() ...")
            resume_rc = lib.device_sdk_resume_printer(inst)
            print(f"  resume_printer() -> {resume_rc}  ({describe(resume_rc)})")
            if resume_rc == 0:
                print("  SUCCESS -- printer should now pick up any pending queued job.")
        else:
            print("\nNOT connected -- most likely the running Liene Photo app already "
                  "holds the USB interface claimed (libusb busy), or the device is "
                  "asleep/unreachable at the USB level. Not attempting resume_printer().")
    finally:
        if not use_singleton:
            print("disconnecting + destroying instance ...")
            lib.device_sdk_disconnect(inst)
            lib.device_sdk_destroy_instance(inst)

    return ResumeResult(
        dylib=dylib_path,
        version=version,
        connect_rc=rc,
        connected=connected,
        resume_rc=resume_rc,
        success=resume_rc == 0,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dylib", type=Path, default=None)
    ap.add_argument("--serial", default=SERIAL)
    ap.add_argument("--use-singleton", action="store_true",
                     help="use device_sdk_get_instance() (process-wide singleton) "
                          "instead of a fresh device_sdk_create_instance()")
    args = ap.parse_args()

    try:
        resume_printer(
            dylib=args.dylib,
            serial=args.serial,
            use_singleton=args.use_singleton,
        )
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    sys.exit(main())
