#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Prepare the project under build/fpga/de25_nano; Quartus requires Linux/Windows."""
import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def firmware_hex(elf: Path, out: Path, words: int) -> None:
    """Convert PT_LOAD segments to a $readmemh word image (little-endian)."""
    data = elf.read_bytes()
    phoff = struct.unpack_from("<I", data, 28)[0]
    phnum = struct.unpack_from("<H", data, 44)[0]
    phentsize = struct.unpack_from("<H", data, 42)[0]
    base = 0x80000000
    mem = [0] * words
    for i in range(phnum):
        p = phoff + i * phentsize
        ptype, off, vaddr, _paddr, filesz, memsz = struct.unpack_from("<6I", data, p)
        if ptype != 1:
            continue
        if not base <= vaddr and vaddr + memsz <= base + words * 4:
            raise SystemExit(f"segment {vaddr:#x} outside RAM")
        for j in range(filesz):
            byte = data[off + j]
            w = (vaddr - base + j) // 4
            mem[w] |= byte << (8 * ((vaddr + j) & 3))
    out.write_text("".join(f"{w:08x}\n" for w in mem))
    print(f"firmware.hex: {words} words from {elf}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prep-only", action="store_true", help="generate inputs, do not run Quartus")
    parser.add_argument("--cross-compile", default="riscv32-unknown-elf-")
    parser.add_argument("--board", action="store_true",
                        help="board firmware variant: skip the external-IRQ step (no on-board source)")
    args = parser.parse_args()

    out = ROOT / "build" / "fpga" / "de25_nano"
    gen = out / "generated"
    gen.mkdir(parents=True, exist_ok=True)
    cfg = json.loads((ROOT / "config" / "platform.json").read_text())
    cfg["uart_div"] = 434
    (gen / "platform.json").write_text(json.dumps(cfg, indent=2) + "\n")
    subprocess.run([sys.executable, str(ROOT / "tools" / "configure.py"), "--viewer",
                    "--viewer-dir", str(gen), "--config", str(gen / "platform.json")], check=True)
    rtl = os.path.relpath(ROOT / "rtl", out).replace(os.sep, "/")
    project = (HERE / "kv32_de25.qsf").read_text().replace("../../rtl/", rtl + "/")
    (out / "kv32_de25.qsf").write_text(project)
    for name in ("kv32_de25_top.sv", "kv32_de25.sdc"):
        shutil.copy(HERE / name, out / name)

    board = "1" if args.board else "0"
    firmware_out = out / "firmware" / ("board" if args.board else "bench")
    elf = firmware_out / "kv32-firmware.elf"
    subprocess.run(["make", "-C", str(ROOT / "firmware"), f"CROSS_COMPILE={args.cross_compile}",
                    f"BOARD={board}", f"OUT={firmware_out}", "-B"], check=True)
    firmware_hex(elf, out / "firmware.hex", 32768)

    if args.prep_only:
        print(f"prepared in {out}; copy the repo including build/fpga/de25_nano to a Quartus machine")
        return 0
    if not shutil.which("quartus_sh"):
        print("quartus_sh not found; use --prep-only and build on a Quartus machine", file=sys.stderr)
        return 2
    subprocess.run(["quartus_sh", "--flow", "compile", "kv32_de25"], cwd=out, check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
