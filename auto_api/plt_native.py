#!/usr/bin/env python3
"""Thin ctypes wrapper over Liene Photo's native PLT generator dylib."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_APP_PATH = Path("/Applications/Liene Photo.app")
FRAMEWORKS = DEFAULT_APP_PATH / "Contents/Frameworks"
# The generator dylib was renamed in Liene Photo 2.2.x (libplt_generator.dylib
# -> libht_plt_core.dylib) but keeps the identical C ABI. Likewise the logger
# (liblogger.dylib -> libht_logger_core.dylib). Try the new names first, then
# fall back to the pre-2.2 names so we work against either installed version.
DYLIB_CANDIDATES = ("libht_plt_core.dylib", "libplt_generator.dylib")
LOGGER_CANDIDATES = ("libht_logger_core.dylib", "liblogger.dylib")
DEFAULT_DYLIB = FRAMEWORKS / DYLIB_CANDIDATES[0]
DEFAULT_LOGGER = FRAMEWORKS / LOGGER_CANDIDATES[0]
DEFAULT_MEDIA_TYPE = 2030
DEFAULT_KP = 42.0

_LIB: ctypes.CDLL | None = None


@dataclass
class BinaryMask:
    data: bytes
    width: int
    height: int
    channels: int


def resolve_dylib_path(dylib: Path | None = None) -> Path:
    if dylib is not None:
        path = dylib.expanduser()
        if path.exists():
            return path
        raise FileNotFoundError(f"dylib not found: {path} (passed explicitly)")
    tried = []
    for name in DYLIB_CANDIDATES:
        candidate = (FRAMEWORKS / name).expanduser()
        tried.append(str(candidate))
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        "PLT generator dylib not found. Tried:\n  " + "\n  ".join(tried) + "\n"
        f"(expected a stable installed bundle under {DEFAULT_APP_PATH}; "
        "if the app lives elsewhere, pass --dylib)"
    )


def load_library(dylib: Path | None = None) -> ctypes.CDLL:
    global _LIB
    dylib_path = resolve_dylib_path(dylib)
    if _LIB is not None:
        return _LIB

    for logger_name in LOGGER_CANDIDATES:
        logger = dylib_path.parent / logger_name
        if logger.exists():
            ctypes.CDLL(str(logger), mode=getattr(ctypes, "RTLD_GLOBAL", 0))
            break

    lib = ctypes.CDLL(str(dylib_path))
    lib.plt_generator_set_log_level.argtypes = [ctypes.c_int]
    lib.plt_generator_set_log_level.restype = None
    lib.plt_generate_from_file.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_double,
    ]
    lib.plt_generate_from_file.restype = ctypes.c_void_p
    lib.plt_generate_from_data.argtypes = [
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_double,
    ]
    lib.plt_generate_from_data.restype = ctypes.c_void_p
    lib.plt_free_string.argtypes = [ctypes.c_void_p]
    lib.plt_free_string.restype = None
    lib.plt_get_default_config.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.plt_get_default_config.restype = ctypes.c_int
    lib.plt_get_binary_mask_from_file.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.plt_get_binary_mask_from_file.restype = ctypes.c_void_p
    lib.plt_get_binary_mask_from_data.argtypes = [
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.plt_get_binary_mask_from_data.restype = ctypes.c_void_p
    lib.plt_free_binary_mask.argtypes = [ctypes.c_void_p]
    lib.plt_free_binary_mask.restype = None
    _LIB = lib
    return lib


def set_log_level(level: int, dylib: Path | None = None) -> None:
    load_library(dylib).plt_generator_set_log_level(level)


def _normalize_config(config_json: str | dict | None) -> bytes | None:
    if config_json is None:
        return None
    if isinstance(config_json, dict):
        return json.dumps(config_json).encode()
    return str(config_json).encode()


def _trace_enabled() -> bool:
    value = os.environ.get("AUTO_API_TRACE_PLT_NATIVE", "")
    return value.strip().lower() not in {"", "0", "false", "no"}


def _trace_call(
    *,
    mode: str,
    image_path: Path | None,
    width: int | None,
    height: int | None,
    channels: int | None,
    config_bytes: bytes | None,
    media_type: int,
    dilation: float,
    angle: float,
    kp: float,
) -> None:
    if not _trace_enabled():
        return
    print("[plt_native] about to call native generator")
    print(f"  mode={mode}")
    if image_path is not None:
        print(f"  image_path={image_path}")
    if width is not None and height is not None and channels is not None:
        print(f"  image_shape={width}x{height}x{channels}")
    print(f"  media_type={media_type}")
    print(f"  dilation={dilation}")
    print(f"  angle={angle}")
    print(f"  kp={kp}")
    if config_bytes is None:
        print("  config_json=None")
    else:
        preview = config_bytes.decode(errors="replace")
        if len(preview) > 300:
            preview = preview[:300] + "..."
        print(f"  config_json={preview}")


def _take_owned_string(ptr: int, dylib: Path | None = None) -> str:
    lib = load_library(dylib)
    if not ptr:
        raise RuntimeError("native PLT generator returned NULL")
    try:
        return ctypes.string_at(ptr).decode()
    finally:
        lib.plt_free_string(ptr)


def get_default_config(dylib: Path | None = None) -> str:
    lib = load_library(dylib)
    buf = ctypes.create_string_buffer(4096)
    written = ctypes.c_int()
    rc = lib.plt_get_default_config(buf, len(buf), ctypes.byref(written))
    if rc != 0:
        raise RuntimeError(f"plt_get_default_config failed with rc={rc}")
    return buf.value[:written.value].decode()


def generate_from_file(
    image_path: Path,
    config_json: str | dict | None = None,
    media_type: int = DEFAULT_MEDIA_TYPE,
    dilation: float = -1.0,
    angle: float = 0.0,
    kp: float = DEFAULT_KP,
    dylib: Path | None = None,
) -> str:
    lib = load_library(dylib)
    config_bytes = _normalize_config(config_json)
    _trace_call(
        mode="file",
        image_path=image_path,
        width=None,
        height=None,
        channels=None,
        config_bytes=config_bytes,
        media_type=int(media_type),
        dilation=float(dilation),
        angle=float(angle),
        kp=float(kp),
    )
    ptr = lib.plt_generate_from_file(
        str(image_path).encode(),
        config_bytes,
        int(media_type),
        float(dilation),
        float(angle),
        float(kp),
    )
    return _take_owned_string(ptr, dylib)


def generate_from_data(
    image_bytes: bytes,
    width: int,
    height: int,
    channels: int,
    config_json: str | dict | None = None,
    media_type: int = DEFAULT_MEDIA_TYPE,
    dilation: float = -1.0,
    angle: float = 0.0,
    kp: float = DEFAULT_KP,
    dylib: Path | None = None,
) -> str:
    lib = load_library(dylib)
    buf = (ctypes.c_ubyte * len(image_bytes)).from_buffer_copy(image_bytes)
    config_bytes = _normalize_config(config_json)
    _trace_call(
        mode="data",
        image_path=None,
        width=int(width),
        height=int(height),
        channels=int(channels),
        config_bytes=config_bytes,
        media_type=int(media_type),
        dilation=float(dilation),
        angle=float(angle),
        kp=float(kp),
    )
    ptr = lib.plt_generate_from_data(
        buf,
        int(width),
        int(height),
        int(channels),
        config_bytes,
        int(media_type),
        float(dilation),
        float(angle),
        float(kp),
    )
    return _take_owned_string(ptr, dylib)


def get_binary_mask_from_file(
    image_path: Path,
    threshold: int = 0x7F,
    dylib: Path | None = None,
) -> BinaryMask:
    lib = load_library(dylib)
    width = ctypes.c_int()
    height = ctypes.c_int()
    channels = ctypes.c_int()
    ptr = lib.plt_get_binary_mask_from_file(
        str(image_path).encode(),
        int(threshold),
        ctypes.byref(width),
        ctypes.byref(height),
        ctypes.byref(channels),
    )
    if not ptr:
        raise RuntimeError("native binary-mask generation returned NULL")
    try:
        size = width.value * height.value * channels.value
        data = ctypes.string_at(ptr, size)
    finally:
        lib.plt_free_binary_mask(ptr)
    return BinaryMask(data=data, width=width.value, height=height.value, channels=channels.value)


def _parse_config_arg(config_path: Path | None) -> str | None:
    if config_path is None:
        return None
    return config_path.read_text()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, help="input PNG/JPG for native PLT generation")
    ap.add_argument("--out", type=Path, help="where to write the generated cut.plt")
    ap.add_argument("--config-json", type=Path, help="override config JSON file")
    ap.add_argument("--media-type", type=int, default=DEFAULT_MEDIA_TYPE)
    ap.add_argument("--dilation", type=float, default=-1.0)
    ap.add_argument("--angle", type=float, default=0.0)
    ap.add_argument("--kp", type=float, default=DEFAULT_KP)
    ap.add_argument("--log-level", type=int, default=None)
    ap.add_argument("--dylib", type=Path, default=None)
    ap.add_argument("--dump-default-config", action="store_true")
    args = ap.parse_args()

    if args.log_level is not None:
        set_log_level(args.log_level, dylib=args.dylib)

    if args.dump_default_config:
        print(get_default_config(dylib=args.dylib))
        return 0

    if args.image is None:
        raise SystemExit("--image is required unless --dump-default-config is used")

    text = generate_from_file(
        image_path=args.image,
        config_json=_parse_config_arg(args.config_json),
        media_type=args.media_type,
        dilation=args.dilation,
        angle=args.angle,
        kp=args.kp,
        dylib=args.dylib,
    )
    if args.out:
        args.out.write_text(text)
        print(f"wrote {args.out} ({len(text)} bytes)")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
