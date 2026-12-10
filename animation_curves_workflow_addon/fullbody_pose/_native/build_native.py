# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-platform Zig C99 build script for fbik_kernel + vendored MIT DAQP.

Compiles fbik_kernel.c and vendor/daqp/src/*.c into a single zero-dependency shared
library with AVX2/FMA (-mcpu=x86_64_v3) tuning on x86_64.
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KERNEL_SRC = HERE / "fbik_kernel.c"
DAQP_DIR = HERE / "vendor" / "daqp"
DAQP_INC = DAQP_DIR / "include"
DAQP_SRCS = (
    "api.c",
    "auxiliary.c",
    "avi.c",
    "bnb.c",
    "daqp.c",
    "daqp_prox.c",
    "eq_elim.c",
    "factorization.c",
    "hierarchical.c",
    "multistage.c",
    "presolve.c",
    "utils.c",
)


def default_output_and_target() -> tuple[Path, str]:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    if sys_name == "windows":
        return HERE / "fbik_kernel_win64.dll", "x86_64-windows-gnu"
    if sys_name == "darwin":
        arch = "aarch64" if ("arm" in machine or "aarch64" in machine) else "x86_64"
        return HERE / "libfbik_kernel_macos.dylib", f"{arch}-macos"
    arch = "aarch64" if ("arm" in machine or "aarch64" in machine) else "x86_64"
    return HERE / "libfbik_kernel_linux64.so", f"{arch}-linux-gnu"


def find_zig(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    env_zig = os.environ.get("ZIG_EXE")
    if env_zig:
        p = Path(env_zig)
        if p.is_file():
            return p
    w = shutil.which("zig")
    if w:
        return Path(w)
    for parent in HERE.parents:
        cand_root = parent / "runtime" / "tools" / "zig"
        if cand_root.is_dir():
            exe_name = "zig.exe" if platform.system().lower() == "windows" else "zig"
            for exe in cand_root.rglob(exe_name):
                if exe.is_file():
                    return exe
    return None


def main(argv: list[str] | None = None) -> int:
    out_default, target_default = default_output_and_target()
    parser = argparse.ArgumentParser(description="Compile fbik_kernel + MIT DAQP via zig cc")
    parser.add_argument("--zig", help="Path to zig executable")
    parser.add_argument("--output", type=Path, default=out_default)
    parser.add_argument("--target", default=target_default)
    parser.add_argument("--mcpu", default="x86_64_v3")
    args = parser.parse_args(argv)

    zig = find_zig(args.zig)
    if zig is None:
        print("zig executable not found; pass --zig or install zig.", file=sys.stderr)
        return 1

    daqp_files = [DAQP_DIR / "src" / name for name in DAQP_SRCS]
    missing = [str(p) for p in [KERNEL_SRC, *daqp_files] if not p.is_file()]
    if missing:
        print("Missing source files:", missing, file=sys.stderr)
        return 1

    cmd = [
        str(zig), "cc",
        "-std=c99",
        "-shared",
        "-O3",
        "-fno-math-errno",
        "-I", str(DAQP_INC),
    ]
    if args.target:
        cmd.extend(["-target", args.target])
        if args.target.startswith("x86_64") and args.mcpu:
            cmd.append(f"-mcpu={args.mcpu}")
    if not (args.target and "windows" in args.target):
        cmd.append("-fPIC")
    cmd.append(str(KERNEL_SRC))
    cmd.extend(str(p) for p in daqp_files)
    cmd.extend(["-o", str(args.output)])
    if args.target and "linux" in args.target:
        cmd.append("-lm")

    print("Running:", " ".join(cmd))
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        return res.returncode

    for pat in ("*.lib", "*.pdb", "*.exp"):
        for extra in args.output.parent.glob(pat):
            extra.unlink()
    print(f"Built: {args.output} ({args.output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
