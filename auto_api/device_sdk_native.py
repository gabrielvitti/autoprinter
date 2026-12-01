#!/usr/bin/env python3
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

try:
    from . import resume_native
except ImportError:
    import resume_native


CallbackFn = ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_void_p)


class PrintCutJobParams(ctypes.Structure):
    _fields_ = [
        ("channel", ctypes.c_int),
        ("copies", ctypes.c_int),
        ("media_size", ctypes.c_int),
        ("media_type", ctypes.c_int),
        ("job_type", ctypes.c_int),
        ("print_file_size", ctypes.c_int),
        ("cut_file_size", ctypes.c_int),
    ]


# Field offsets below were recovered by disassembling
# RawProtocolManager::parseGetJobInfoResponse (arm64, libdevice_sdk.dylib
# 1.0.11). That function is the thing that actually populates a JobInfo*
# from the device's "get-job-info" response, so these offsets are the
# ones that matter for real polling. Regions we didn't map (an internal
# std::string "document" field plus whatever else lives between the two
# int clusters) are left as opaque padding so the struct's total size is
# generously larger than anything the SDK could plausibly write --
# get_job_info() is a raw C call and if our buffer were *too small* the
# SDK would write past the end of it into unrelated Python heap memory.
# Overshooting the size is safe; undershooting is not.
class JobInfo(ctypes.Structure):
    _fields_ = [
        ("job_id", ctypes.c_int),  # 0x000
        ("job_type", ctypes.c_int),  # 0x004
        ("_reserved_008", ctypes.c_ubyte * (0x110 - 0x008)),
        ("job_state", ctypes.c_int),  # 0x110
        ("job_sub_state", ctypes.c_int),  # 0x114
        ("job_state_reason", ctypes.c_int),  # 0x118
        ("printing_page_number", ctypes.c_int),  # 0x11c
        ("_reserved_120", ctypes.c_ubyte * (0x128 - 0x120)),
        ("copies", ctypes.c_int),  # 0x128
        ("channel", ctypes.c_int),  # 0x12c
        ("media_size", ctypes.c_int),  # 0x130
        ("media_type", ctypes.c_int),  # 0x134
        ("document_format", ctypes.c_int),  # 0x138
        ("file_size", ctypes.c_int),  # 0x13c
        ("transfer_status", ctypes.c_int),  # 0x140
        ("transfer_size", ctypes.c_int),  # 0x144
        ("job_send_time", ctypes.c_int),  # 0x148
        ("job_recv_time", ctypes.c_int),  # 0x14c
        ("transfer_time", ctypes.c_int),  # 0x150
        ("print_time", ctypes.c_int),  # 0x154
        ("cut_time", ctypes.c_int),  # 0x158
        ("_reserved_tail", ctypes.c_ubyte * 0x80),  # safety slack past last known field
    ]

    def as_dict(self) -> dict:
        return {
            name: getattr(self, name)
            for name, _ in self._fields_
            if not name.startswith("_reserved")
        }


@dataclass
class NativeJobResult:
    connect_rc: int
    create_rc: int
    connected: bool
    device_job_id: int
    print_bytes: int
    cut_bytes: int

    @property
    def success(self) -> bool:
        return self.connect_rc == 0 and self.create_rc == 0 and self.device_job_id > 0


def load_sdk(dylib: Path | None = None) -> ctypes.CDLL:
    path = resume_native.resolve_dylib_path(dylib)
    lib = resume_native.load_sdk(path)
    lib.device_sdk_create_print_cut_job.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(PrintCutJobParams),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.POINTER(ctypes.c_uint),
        CallbackFn,
        ctypes.c_void_p,
    ]
    lib.device_sdk_create_print_cut_job.restype = ctypes.c_int
    lib.device_sdk_get_job_info.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.POINTER(JobInfo),
    ]
    lib.device_sdk_get_job_info.restype = ctypes.c_int
    lib.device_sdk_cancel_job.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    lib.device_sdk_cancel_job.restype = ctypes.c_int
    return lib


@contextmanager
def connected_instance(
    dylib: Path | None = None,
    serial: str = resume_native.SERIAL,
    use_singleton: bool = False,
):
    lib = load_sdk(dylib)
    inst = (
        lib.device_sdk_get_instance()
        if use_singleton
        else lib.device_sdk_create_instance()
    )
    if not inst:
        raise RuntimeError("failed to obtain DeviceSDK instance")

    try:
        connect_rc = lib.device_sdk_connect_by_serial(inst, serial.encode())
        connected = bool(lib.device_sdk_is_connected(inst))
        yield lib, inst, connect_rc, connected
    finally:
        if not use_singleton:
            lib.device_sdk_disconnect(inst)
            lib.device_sdk_destroy_instance(inst)


def _byte_buffer(data: bytes) -> tuple[ctypes.Array[ctypes.c_ubyte], ctypes.POINTER(ctypes.c_ubyte)]:
    if not data:
        buf = (ctypes.c_ubyte * 1)()
        ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        return buf, ptr
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    return buf, ptr


def submit_print_cut_job(
    jpg_path: Path,
    plt_path: Path,
    media_size: int,
    media_type: int,
    job_type: int,
    copies: int = 1,
    channel: int = 0,
    dylib: Path | None = None,
    serial: str = resume_native.SERIAL,
    use_singleton: bool = False,
    resume_first: bool = False,
    progress_cb: CallbackFn | None = None,
) -> NativeJobResult:
    print_data = jpg_path.read_bytes()
    cut_data = plt_path.read_bytes()
    params = PrintCutJobParams(
        channel=channel,
        copies=copies,
        media_size=media_size,
        media_type=media_type,
        job_type=job_type,
        print_file_size=len(print_data),
        cut_file_size=len(cut_data),
    )
    print_buf, print_ptr = _byte_buffer(print_data)
    cut_buf, cut_ptr = _byte_buffer(cut_data)
    callback = progress_cb or CallbackFn(lambda _job_id, _status, _ctx: None)
    out_job_id = ctypes.c_uint(0)

    with connected_instance(
        dylib=dylib,
        serial=serial,
        use_singleton=use_singleton,
    ) as (lib, inst, connect_rc, connected):
        if connect_rc != 0 and not connected:
            return NativeJobResult(
                connect_rc=connect_rc,
                create_rc=-1,
                connected=connected,
                device_job_id=0,
                print_bytes=len(print_data),
                cut_bytes=len(cut_data),
            )
        if resume_first:
            lib.device_sdk_resume_printer(inst)
        create_rc = lib.device_sdk_create_print_cut_job(
            inst,
            ctypes.byref(params),
            print_ptr,
            cut_ptr,
            ctypes.byref(out_job_id),
            callback,
            None,
        )
        return NativeJobResult(
            connect_rc=connect_rc,
            create_rc=create_rc,
            connected=connected,
            device_job_id=int(out_job_id.value),
            print_bytes=len(print_data),
            cut_bytes=len(cut_data),
        )
