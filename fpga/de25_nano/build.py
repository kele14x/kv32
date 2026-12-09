#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Prepare and build the KV32 DE25-Nano Quartus project.

Runs anywhere Python 3 does; the Quartus steps need quartus_sh on PATH
(Linux/Windows, Quartus Prime Pro 25.1+). Without Quartus, --prep-only
generates the config header and firmware.hex so the project can be copied
to a Quartus machine and built there with:

    quartus_sh --flow compile kv32_de25
"""
import argparse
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
    parser.add_argument("--llvm-prefix", default="/opt/homebrew/opt/llvm")
    parser.add_argument("--board", action="store_true",
                        help="board firmware variant: skip the external-IRQ step (no on-board source)")
    args = parser.parse_args()

    gen = HERE / "generated"
    gen.mkdir(exist_ok=True)
    # Config header from the default platform.json (128 KiB RAM, DIV for 50 MHz).
    # UART_DIV=434 gives ~115200 baud at 50 MHz; the firmware only polls STATUS,
    # so any divider works functionally.
    import json
    cfg = json.loads((ROOT / "config" / "platform.json").read_text())
    cfg["uart_div"] = 434
    (gen / "platform.json").write_text(json.dumps(cfg, indent=2) + "\n")
    subprocess.run([sys.executable, str(ROOT / "tools" / "configure.py"), "--viewer",
                    "--config", str(gen / "platform.json")], check=True)
    shutil.copy(ROOT / "config" / "kv32_config.svh", gen / "kv32_config.svh")

    # Build firmware. --board skips the external-IRQ step (no board source).
    board = "1" if args.board else "0"
    elf = ROOT / "firmware" / "build" / "kv32-firmware.elf"
    subprocess.run(["make", "-C", str(ROOT / "firmware"), f"LLVM_PREFIX={args.llvm_prefix}",
                    f"BOARD={board}", "-B"], check=True)
    firmware_hex(elf, HERE / "firmware.hex", 32768)

    if args.prep_only:
        print("prepared; copy fpga/de25_nano to a Quartus machine and run: quartus_sh --flow compile kv32_de25")
        return 0
    if not shutil.which("quartus_sh"):
        print("quartus_sh not found; use --prep-only and build on a Quartus machine", file=sys.stderr)
        return 2
    subprocess.run(["quartus_sh", "--flow", "compile", "kv32_de25"], cwd=HERE, check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
