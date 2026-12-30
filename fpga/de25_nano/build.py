#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Prepare DE25-Nano inputs. Preparation is not hardware sign-off."""
import argparse
import hashlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
import kv32_platform_config as platform_config

# Acceptance contract for this board and its fixed bare-metal firmware ABI.
# The validated values, not these comparison literals, drive generated inputs.
BOARD_LAYOUT = {
    "ram_base": 0x80000000, "ram_bytes": 0x20000, "reset_pc": 0x80000000,
    "mtvec_reset": 0x80000100, "test_tohost": 0x80001000,
    "msip_addr": 0x02000000, "mtimecmp_addr": 0x02004000, "mtime_addr": 0x0200BFF8,
    "uart_tx_addr": 0x10000000, "uart_status_addr": 0x10000004,
}
CLOCK_HZ = 50_000_000
UART_BAUD = 115_200
GATE_H_WARNING = (
    "Gate H BLOCKED — preparation for review: pin and I/O-standard assignments follow the Terasic "
    "DE25-Nano User Manual rev B, and local Quartus 26.3.1 compile/LED bring-up passed; external "
    "UART capture, standalone flash boot and formal Gate H evidence review remain pending."
)
ELF_HEADER = struct.Struct("<16sHHIIIIIHHHHHH")
PROGRAM_HEADER = struct.Struct("<8I")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def board_config(path):
    cfg = platform_config.load_validated(path, harness=False)
    for key, expected in BOARD_LAYOUT.items():
        require(cfg[key] == expected,
                f"DE25-Nano only supports the default 128 KiB firmware layout: "
                f"{key}={cfg[key]:#x}, expected {expected:#x}")
    cfg.update(clock_hz=CLOCK_HZ, uart_div=(CLOCK_HZ + UART_BAUD // 2) // UART_BAUD)
    platform_config.validate_platform(cfg)
    return cfg


def elf_image(elf, cfg):
    """Validate ELF32 little-endian statically linked RISC-V PT_LOADs, then pack words."""
    data = elf.read_bytes()
    require(len(data) >= ELF_HEADER.size, "truncated ELF header")
    ident, kind, machine, version, entry, phoff, _, flags, ehsize, phsize, count, *_ = ELF_HEADER.unpack_from(data)
    require(ident[:7] == b"\x7fELF\x01\x01\x01", "expected ELF32 little-endian version 1")
    require((kind, machine, version) == (2, 243, 1), "expected a RISC-V executable")
    require((flags & ~1) == 0 and ehsize == ELF_HEADER.size, "unsupported ELF flags or header size")
    require(entry == cfg["reset_pc"], "ELF entry must equal RESET_PC")
    require(phsize == PROGRAM_HEADER.size and 0 < count < 0xffff and phoff >= ehsize
            and phoff + count * phsize <= len(data), "invalid or truncated ELF program header table")

    base, size, tohost = (cfg[key] for key in ("ram_base", "ram_bytes", "test_tohost"))
    limit = base + size
    segments = []
    for i in range(count):
        ptype, off, addr, paddr, filesz, memsz, perm, align = PROGRAM_HEADER.unpack_from(data, phoff + i * phsize)
        require(ptype not in (2, 3), "dynamic/interpreted ELF is unsupported")
        if ptype == 0:
            continue
        require(off + filesz <= len(data), "ELF segment outside file (truncated payload)")
        if ptype != 1:
            continue
        require(filesz <= memsz, "ELF PT_LOAD filesz exceeds memsz")
        require(addr == paddr, "ELF PT_LOAD virtual and physical addresses must match")
        end = addr + memsz  # Python integers do not silently wrap at 32 bits.
        require(end <= 1 << 32, f"ELF PT_LOAD [{addr:#x}, {end:#x}) overflows 32-bit address space")
        require(base <= addr < limit and end <= limit,
                f"ELF PT_LOAD [{addr:#x}, {end:#x}) outside RAM [{base:#x}, {limit:#x})")
        require(not memsz or end <= tohost or addr >= tohost + 4, "ELF PT_LOAD overlaps reserved tohost word")
        require((perm & ~7) == 0 and (align <= 1 or
                ((align & (align - 1)) == 0 and (addr - off) % align == 0)), "invalid ELF PT_LOAD flags or alignment")
        if memsz:
            segments.append((addr, end, off, filesz, perm))

    previous_end = base
    for addr, end, *_ in sorted(segments):
        require(addr >= previous_end, "overlapping ELF PT_LOAD segments")
        previous_end = end
    for name in ("reset_pc", "mtvec_reset"):
        pc = cfg[name]
        for addr, _, off, filesz, perm in segments:
            if (perm & 1) and addr <= pc and pc + 2 <= addr + filesz:
                parcel = struct.unpack_from("<H", data, off + pc - addr)[0]
                require((parcel & 3) != 3 or ((parcel & 31) != 31 and pc + 4 <= addr + filesz),
                        f"{name}: unsupported instruction length or truncated executable entry")
                break
        else:
            raise ValueError(f"{name}: ELF must provide file-backed executable entry bytes")

    mem = bytearray(size)  # BSS and holes are zero; copy each initialized span exactly once.
    for addr, _, off, filesz, _ in segments:
        start = addr - base
        mem[start:start + filesz] = data[off:off + filesz]
    image = "".join(f"{word:08x}\n" for (word,) in struct.iter_unpack("<I", mem))
    return image.encode("ascii"), segments


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data)
            output.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def firmware_hex(elf, out, cfg):
    require(elf.resolve() != out.resolve(), "ELF input and HEX output must be different files")
    out.unlink(missing_ok=True)  # An earlier successful image must not survive a failed conversion.
    image, _ = elf_image(elf, cfg)
    atomic_write(out, image)


def firmware_layout(elf, cfg, segments, prefix):
    nm = subprocess.check_output([prefix + "nm", "-P", "--defined-only", str(elf)], text=True)
    symbols = {fields[0]: int(fields[2], 16) for line in nm.splitlines()
               if len(fields := line.split()) >= 3}
    for symbol, key in (("RAM_ORIGIN", "ram_base"), ("RAM_LENGTH", "ram_bytes"),
                        ("_reset", "reset_pc"), ("_trap_entry", "mtvec_reset")):
        require(symbols.get(symbol) == cfg[key], f"firmware linker symbol {symbol} must match {key}={cfg[key]:#x}")
    lo, hi = (symbols.get(name, -1) for name in ("__stack_bottom", "__stack_top"))
    base, limit = cfg["ram_base"], cfg["ram_base"] + cfg["ram_bytes"]
    require(base <= lo < hi <= limit and lo % 16 == hi % 16 == 0,
            "firmware stack must be a nonempty aligned interval inside RAM")
    require(not any(addr < hi and end > lo for addr, end, *_ in segments)
            and not (lo < cfg["test_tohost"] + 4 and hi > cfg["test_tohost"]),
            "firmware stack overlaps a PT_LOAD or the reserved tohost word")
    return {name: symbols[name] for name in ("RAM_ORIGIN", "RAM_LENGTH", "_reset", "_trap_entry",
                                             "__stack_bottom", "__stack_top")}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(args, out):
    hex_path, manifest = out / "firmware.hex", out / "provenance.json"
    hex_path.unlink(missing_ok=True)
    manifest.unlink(missing_ok=True)
    cfg = board_config(args.config)
    # Enforce the SDC clock constraint against the selected board clock.
    period_ns = 1_000_000_000 / cfg["clock_hz"]
    sdc = HERE / "kv32_de25.sdc"
    require([line.split() for line in sdc.read_text().splitlines() if line.lstrip().startswith("create_clock")]
            == [["create_clock", "-name", "clk50", "-period", f"{period_ns:.3f}", "[get_ports", "CLOCK1_50]"]],
            "DE25-Nano SDC must constrain CLOCK1_50 to the board clock period")

    gen = out / "generated"
    gen.mkdir(parents=True, exist_ok=True)
    config = gen / "platform.json"
    config.write_text(json.dumps(cfg, indent=2) + "\n")
    subprocess.run([sys.executable, "-B", str(ROOT / "tools" / "configure.py"), "--viewer",
                    "--viewer-dir", str(gen), "--config", str(config)], check=True)
    rtl = os.path.relpath(ROOT / "rtl", out).replace(os.sep, "/")
    project = (HERE / "kv32_de25.qsf").read_text().replace("../../rtl/", rtl + "/")
    qsf = out / "kv32_de25.qsf"
    qsf.write_text(project)
    top = out / "kv32_de25_top.sv"
    for name in ("altera_s10_user_rst_clkgate.sv", "kv32_de25_top.sv"):
        shutil.copyfile(HERE / name, out / name)
    shutil.copyfile(sdc, out / sdc.name)
    source_table = []
    for line in project.splitlines():
        if line.startswith("set_global_assignment -name SYSTEMVERILOG_FILE "):
            name = shlex.split(line)[3]
            source_table.append({"path": name, "sha256": digest(out / name)})
    require(source_table and source_table[-1]["path"] == top.name, "missing board top in QSF source table")

    firmware_out = out / "firmware" / ("board" if args.board else "bench")
    elf = firmware_out / "kv32-firmware.elf"
    subprocess.run(["make", "-C", str(ROOT / "firmware"), f"CROSS_COMPILE={args.cross_compile}",
                    f"BOARD={int(args.board)}", f"OUT={firmware_out}", "-B"], check=True)
    image, segments = elf_image(elf, cfg)
    symbols = firmware_layout(elf, cfg, segments, args.cross_compile)
    provenance = {
        "schema_version": 1, "gate_h": "BLOCKED", "warning": GATE_H_WARNING,
        "config": cfg, "clock_period_ns": period_ns, "uart_target_baud": UART_BAUD,
        "hex_words": cfg["ram_bytes"] // 4, "systemverilog_files": source_table,
        "config_source": {"path": os.path.relpath(args.config.resolve(), out), "sha256": digest(args.config)},
        "inputs": {os.path.relpath(path, out): digest(path) for path in (
            HERE / "build.py", ROOT / "tools" / "configure.py", ROOT / "tools" / "kv32_platform_config.py",
            *(ROOT / "firmware" / name for name in ("Makefile", "start.S", "main.c", "link.ld")),
            qsf, out / sdc.name, config, gen / "kv32_config.svh", elf)},
        "firmware_variant": "board" if args.board else "bench", "firmware_symbols": symbols,
        "cross_compiler": subprocess.check_output([args.cross_compile + "gcc", "--version"], text=True).splitlines()[0],
        "hex_sha256": hashlib.sha256(image).hexdigest(),
    }
    atomic_write(manifest, (json.dumps(provenance, indent=2, sort_keys=True) + "\n").encode())
    atomic_write(hex_path, image)
    print(f"firmware.hex: {provenance['hex_words']} words from {elf}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prep-only", action="store_true", help="generate inputs, do not run Quartus")
    parser.add_argument("--out", type=Path, default=ROOT / "build" / "fpga" / "de25_nano",
                        help="project directory under the repository's build/")
    parser.add_argument("--config", type=Path, default=platform_config.DEFAULT_PATH,
                        help="platform JSON (DE25-Nano accepts only the default firmware address layout)")
    parser.add_argument("--cross-compile", default="riscv32-unknown-elf-")
    parser.add_argument("--board", action="store_true",
                        help="board firmware variant: skip the external-IRQ step (no on-board source)")
    args = parser.parse_args()
    out = args.out.resolve()
    if ROOT / "build" not in out.parents:
        parser.error("--out must be inside the repository's build/ directory")
    print(GATE_H_WARNING, file=sys.stderr)
    try:
        prepare(args, out)
        if args.prep_only:
            print(f"prepared in {out}; preserve paths relative to the repository")
            return 0
        if not shutil.which("quartus_sh"):
            raise ValueError("quartus_sh not found; use --prep-only and build on a Quartus machine")
        subprocess.run(["quartus_sh", "--flow", "compile", "kv32_de25"], cwd=out, check=True)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"DE25-Nano: error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
