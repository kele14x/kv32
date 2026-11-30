"""Generate matching RTL/C++ constants and record the tools actually used."""
import argparse
import json
from pathlib import Path
import platform
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def version(command):
    result = subprocess.run(command, text=True, capture_output=True, check=True)
    return (result.stdout or result.stderr).splitlines()[0]


def generated(path, text):
    if path.exists():
        if path.read_text() != text:
            raise ValueError(f"Configuration changed: choose a fresh BUILD_DIR rather than overwrite {path.name}")
    else:
        with path.open("x") as output:
            output.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build-dir", type=Path)
    mode.add_argument("--viewer", action="store_true",
                      help="refresh config/kv32_config.svh for the RTL viewer without build tools")
    parser.add_argument("--verilator", default="verilator")
    parser.add_argument("--cxx", default="clang++")
    args = parser.parse_args()
    if args.build_dir is not None:
        build = args.build_dir.resolve()
        if build == ROOT or ROOT in build.parents:
            parser.error("BUILD_DIR must be outside the source tree")
    raw = json.loads((ROOT / "config/platform.json").read_text())
    keys = ("ram_base", "ram_bytes", "reset_pc", "mtvec_reset", "test_tohost", "clock_hz",
            "msip_addr", "mtimecmp_addr", "mtime_addr", "uart_tx_addr", "uart_status_addr", "uart_div")
    if set(raw) != set(keys):
        parser.error("platform.json must contain exactly the documented configuration keys")
    values = {key: int(raw[key], 0) if isinstance(raw[key], str) else raw[key] for key in keys}
    if any(type(value) is not int or not 0 <= value <= 0xFFFFFFFF for value in values.values()):
        parser.error("configuration values must be unsigned 32-bit integers")
    base, size = values["ram_base"], values["ram_bytes"]
    if base & 3 or size & 3 or size < 0x400 or base + size > 1 << 32:
        parser.error("RAM must be aligned, at least 0x400 bytes, and not wrap")
    for key in ("reset_pc", "mtvec_reset", "test_tohost"):
        if values[key] & 3 or not base <= values[key] <= base + size - 4:
            parser.error(f"{key} must be a complete aligned RAM word")
    if values["clock_hz"] == 0 or values["uart_div"] == 0:
        parser.error("clock_hz 和 uart_div 必须为正整数")
    regions = [(base, size)]
    for key, span in (("msip_addr", 4), ("mtimecmp_addr", 8), ("mtime_addr", 8),
                      ("uart_tx_addr", 4), ("uart_status_addr", 4)):
        address = values[key]
        if address & 3 or address + span > 1 << 32:
            parser.error(f"{key} 必须对齐且不能跨越地址空间上界")
        if any(address < other + length and other < address + span for other, length in regions):
            parser.error(f"{key} 与其他内存/寄存器区域重叠")
        regions.append((address, span))
    sv = "// Generated from config/platform.json; do not edit.\n"
    for key in keys[:4] + keys[6:]:
        sv += f"localparam logic [31:0] {key.upper()} = 32'h{values[key]:08x};\n"
    if args.viewer:
        header = ROOT / "config/kv32_config.svh"
        if not header.exists() or header.read_text() != sv:
            header.write_text(sv)
        print(f"Configured RTL viewer header: {header}")
        return 0
    out = build / "generated"
    out.mkdir(parents=True, exist_ok=True)
    cpp = "// Generated from config/platform.json; do not edit.\n#pragma once\n#include <cstdint>\nnamespace kv32 {\n"
    for key in keys:
        cpp += f"inline constexpr uint32_t {key.upper()} = 0x{values[key]:08x}u;\n"
    cpp += "}\n"
    generated(out / "kv32_config.svh", sv)
    generated(out / "kv32_config.h", cpp)
    tools = {
        "schema_version": 1,
        "verilator": version([args.verilator, "--version"]),
        "cxx": version([args.cxx, "--version"]),
        "python": platform.python_version(),
        "make": version(["make", "--version"]),
        "assertions_enabled": True,
        "fixture_generator": "tests/run_tests.py, fixture_version=5; no cross-compiler",
        "isa_spec_release": "20250508",
        "isa_spec_commit": "584390d9d872835b1bc45ab9ea946b56db3ad485",
        "sail": "not integrated or pinned yet",
        "riscv_arch_test_act4": "not integrated or pinned yet",
    }
    generated(build / "tool_versions.json", json.dumps(tools, indent=2, sort_keys=True) + "\n")
    print(f"Configured RTL and simulator from {ROOT / 'config/platform.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
