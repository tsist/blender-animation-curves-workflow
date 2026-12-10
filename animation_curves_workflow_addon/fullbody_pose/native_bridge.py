# SPDX-License-Identifier: GPL-3.0-or-later
"""Native C99 DAQP whole-body QP-IK ctypes bridge with transparent NumPy fallback."""
from __future__ import annotations

import ctypes
import platform
import sys
from pathlib import Path
from typing import Optional

import numpy as np

_C_DOUBLE_P = ctypes.POINTER(ctypes.c_double)
_C_FLOAT_P = ctypes.POINTER(ctypes.c_float)
_C_INT32_P = ctypes.POINTER(ctypes.c_int32)
_C_INT_P = ctypes.POINTER(ctypes.c_int)
_C_UINT8_P = ctypes.POINTER(ctypes.c_uint8)

_LIB: Optional[ctypes.CDLL] = None
_TRIED: bool = False
_LIB_PATH: str = ""
_LOAD_ERR: str = ""


def _candidate_lib_path() -> Optional[Path]:
    native_dir = Path(__file__).resolve().parent / "_native"
    mach = platform.machine().lower()
    if sys.platform == "win32" and mach in ("amd64", "x86_64"):
        p = native_dir / "fbik_kernel_win64.dll"
        return p if p.is_file() else None
    if sys.platform == "linux" and mach in ("x86_64", "amd64", "aarch64", "arm64"):
        p = native_dir / "libfbik_kernel_linux64.so"
        return p if p.is_file() else None
    if sys.platform == "darwin":
        p = native_dir / "libfbik_kernel_macos.dylib"
        return p if p.is_file() else None
    return None


def load_native_lib() -> Optional[ctypes.CDLL]:
    global _LIB, _TRIED, _LIB_PATH, _LOAD_ERR
    if _TRIED:
        return _LIB
    _TRIED = True
    path = _candidate_lib_path()
    if path is None:
        _LOAD_ERR = "native fbik library not present (using pure-NumPy fallback)"
        return None
    try:
        lib = ctypes.CDLL(str(path))
        lib.fbik_kernel_abi_version.restype = ctypes.c_int
        lib.fbik_kernel_abi_version.argtypes = []
        if int(lib.fbik_kernel_abi_version()) != 1:
            _LOAD_ERR = "fbik native ABI version mismatch"
            return None

        lib.fbik_has_daqp.restype = ctypes.c_int
        lib.fbik_has_daqp.argtypes = []

        lib.fbik_solve_qp_raw.restype = ctypes.c_int
        lib.fbik_solve_qp_raw.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
            _C_INT_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_INT_P,
        ]

        lib.fbik_solve_fullbody.restype = ctypes.c_int
        lib.fbik_solve_fullbody.argtypes = [
            # Skeleton topology
            ctypes.c_int, ctypes.c_int,
            _C_INT32_P, _C_INT32_P, _C_INT32_P, _C_INT32_P, _C_INT32_P,
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
            # State (in/out)
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
            # Joint params & M2 neural prior
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, ctypes.c_double,
            _C_DOUBLE_P, _C_DOUBLE_P, _C_UINT8_P,
            # Tasks
            ctypes.c_int, _C_INT32_P, _C_INT32_P,
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
            # CoM
            ctypes.c_int, _C_DOUBLE_P, ctypes.c_double, ctypes.c_double,
            # Floor
            ctypes.c_int, _C_INT32_P, _C_DOUBLE_P, _C_DOUBLE_P, ctypes.c_double,
            # Capsules & self-collision
            ctypes.c_int, _C_INT32_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
            ctypes.c_int, _C_INT32_P, _C_DOUBLE_P, _C_DOUBLE_P, _C_INT32_P,
            # Solver params
            ctypes.c_int, ctypes.c_double, ctypes.c_double, ctypes.c_double,
            ctypes.c_double, ctypes.c_double,
            # Outputs
            _C_DOUBLE_P, _C_DOUBLE_P, _C_DOUBLE_P,
        ]

        lib.fbik_mlp_forward.restype = ctypes.c_int
        lib.fbik_mlp_forward.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            _C_FLOAT_P, _C_FLOAT_P, _C_FLOAT_P,
            _C_FLOAT_P, _C_FLOAT_P, _C_FLOAT_P, _C_FLOAT_P,
            _C_FLOAT_P, _C_FLOAT_P, _C_FLOAT_P,
        ]

        _LIB = lib
        _LIB_PATH = str(path)
        _LOAD_ERR = ""
        return _LIB
    except Exception as exc:
        _LOAD_ERR = f"failed to load native fbik library: {exc}"
        _LIB = None
        return None


def backend_info() -> dict:
    lib = load_native_lib()
    return {
        "native_loaded": lib is not None,
        "has_daqp": bool(lib.fbik_has_daqp()) if lib is not None else False,
        "path": _LIB_PATH,
        "error": _LOAD_ERR,
    }


def _dptr(arr: Optional[np.ndarray]) -> _C_DOUBLE_P:
    if arr is None or arr.size == 0:
        return _C_DOUBLE_P()
    return arr.ctypes.data_as(_C_DOUBLE_P)


def _i32ptr(arr: Optional[np.ndarray]) -> _C_INT32_P:
    if arr is None or arr.size == 0:
        return _C_INT32_P()
    return arr.ctypes.data_as(_C_INT32_P)


def _u8ptr(arr: Optional[np.ndarray]) -> _C_UINT8_P:
    if arr is None or arr.size == 0:
        return _C_UINT8_P()
    return arr.ctypes.data_as(_C_UINT8_P)


def _fptr(arr: Optional[np.ndarray]) -> _C_FLOAT_P:
    if arr is None or arr.size == 0:
        return _C_FLOAT_P()
    return arr.ctypes.data_as(_C_FLOAT_P)


def run_mlp_forward(
    x_in: np.ndarray,
    w_in: np.ndarray,
    b_in: np.ndarray,
    w_blk1: np.ndarray,
    b_blk1: np.ndarray,
    w_blk2: np.ndarray,
    b_blk2: np.ndarray,
    w_out: np.ndarray,
    b_out: np.ndarray,
) -> np.ndarray:
    """Evaluate reserved M2 residual MLP via C99 AVX2 kernel with NumPy fallback."""
    x_in = np.ascontiguousarray(x_in, dtype=np.float32)
    w_in = np.ascontiguousarray(w_in, dtype=np.float32)
    b_in = np.ascontiguousarray(b_in, dtype=np.float32)
    w_blk1 = np.ascontiguousarray(w_blk1, dtype=np.float32)
    b_blk1 = np.ascontiguousarray(b_blk1, dtype=np.float32)
    w_blk2 = np.ascontiguousarray(w_blk2, dtype=np.float32)
    b_blk2 = np.ascontiguousarray(b_blk2, dtype=np.float32)
    w_out = np.ascontiguousarray(w_out, dtype=np.float32)
    b_out = np.ascontiguousarray(b_out, dtype=np.float32)

    in_dim = int(x_in.shape[0])
    hidden_dim = int(b_in.shape[0])
    out_dim = int(b_out.shape[0])
    n_blocks = int(b_blk1.shape[0]) if b_blk1.ndim == 2 else 0

    lib = load_native_lib()
    if lib is not None:
        y_out = np.zeros(out_dim, dtype=np.float32)
        rc = lib.fbik_mlp_forward(
            in_dim, hidden_dim, out_dim, n_blocks,
            _fptr(x_in), _fptr(w_in), _fptr(b_in),
            _fptr(w_blk1), _fptr(b_blk1), _fptr(w_blk2), _fptr(b_blk2),
            _fptr(w_out), _fptr(b_out), _fptr(y_out),
        )
        if rc > 0:
            return y_out

    # Pure-NumPy fallback
    def _gelu(v: np.ndarray) -> np.ndarray:
        return 0.5 * v * (1.0 + np.tanh(0.7978845608 * (v + 0.044715 * v * v * v)))

    h = _gelu(w_in @ x_in + b_in)
    for k in range(n_blocks):
        t = _gelu(w_blk1[k] @ h + b_blk1[k])
        h = h + (w_blk2[k] @ t + b_blk2[k])
    return (w_out @ h + b_out).astype(np.float32)
