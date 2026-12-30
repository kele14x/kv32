#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Rebuild board review fixtures, simulate the prepared project, and optionally synthesize it."""
import argparse
import json
import os
from pathlib import Path
import runpy
import shlex
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "fpga" / "de25_nano" / "build.py"
BUILD = ROOT / "build"
PREP = runpy.run_path(str(BOARD))
CONFIG = ROOT / "config" / "platform.json"
BASE = 0x80000000
END = BASE + 0x20000


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def command(args, cwd, log, code=0, reason=None):
    line = f"(cd {shlex.quote(str(cwd))} && {shlex.join(map(str, args))})"
    print(line, flush=True)
    result = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    log.write_text(f"$ {line}\n{result.stdout}\nexit={result.returncode}\n")
    status = result.returncode != 0 if code is None else result.returncode == code
    check(status and (reason is None or reason in result.stdout), f"unexpected result: {log}")
    return result.stdout


def fixture(segments):
    """Create a small executable with independent reset/trap entries and optional PT_LOADs."""
    entry = b"\x13\x00\x00\x00"
    common = [(BASE, entry, 4), (BASE + 0x100, entry, 4)]
    count = len(segments) + len(common)
    head = PREP["ELF_HEADER"].pack(b"\x7fELF\x01\x01\x01".ljust(16, b"\0"), 2, 243, 1, BASE,
                                    52, 0, 1, 52, 32, count, 0, 0, 0)
    table, data = bytearray(), bytearray()
    for addr, payload, memsz in common + segments:
        table += PREP["PROGRAM_HEADER"].pack(1, 52 + 32 * count + len(data), addr, addr,
                                              len(payload), memsz, 5, 1)
        data += payload
    return head + table + data


def self_test(out):
    cfg = PREP["board_config"](CONFIG)
    check((cfg["clock_hz"], cfg["uart_div"]) == (50_000_000, 434), "bad board timing")
    check(PREP["platform_config"].load(CONFIG)["clock_hz"] == 10_000_000, "base clock polluted")
    check(PREP["platform_config"].load(CONFIG)["uart_div"] == 87, "base UART polluted")
    good = fixture([(END - 4, b"\x12\x34\x56\x78", 4), (BASE + 0x1040, b"\x99", 8)])
    elf, image = out / "boundary.elf", out / "boundary.hex"
    elf.write_bytes(good)
    PREP["firmware_hex"](elf, image, cfg)
    words = image.read_text().splitlines()
    check(len(words) == 32768 and words[0] == words[0x100 // 4] == "00000013" and words[-1] == "78563412"
          and words[0x1040 // 4:0x1040 // 4 + 2] == ["00000099", "00000000"]
          and words[0x1000 // 4] == "00000000", "wrong image length, endian, entry, BSS or gap")
    print("PASS exact RAM end, 32768 words, little endian, boot/trap bytes, BSS and reserved word")
    tests = [
        ("pure-bss-past-end", fixture([(END - 4, b"", 8)]), "outside RAM"),
        ("too-low", fixture([(BASE - 4, b"", 4)]), "outside RAM"),
        ("too-high", fixture([(END, b"", 4)]), "outside RAM"),
        ("overflow", fixture([(0xfffffffc, b"", 8)]), "overflows 32-bit"),
        ("filesz-gt-memsz", fixture([(END - 4, b"1234", 3)]), "filesz exceeds memsz"),
        ("program-table", good[:83], "truncated ELF program header table"),
        ("elf-header", good[:51], "truncated ELF header"),
        ("file-payload", good[:-1], "outside file"),
        ("paddr-mismatch", good[:64] + struct.pack("<I", BASE + 4) + good[68:], "virtual and physical"),
        ("overlap", fixture([(BASE, b"", 4)]), "overlapping ELF PT_LOAD"),
        ("tohost-overlap", fixture([(BASE + 0x1000, b"", 4)]), "reserved tohost"),
    ]
    for name, content, reason in tests:
        bad = out / (name + ".elf")
        bad.write_bytes(content)
        destination = out / (name + ".hex")
        destination.write_text("old image\n")
        try:
            PREP["firmware_hex"](bad, destination, cfg)
        except ValueError as error:
            check(reason in str(error) and not destination.exists(), f"{name}: wrong failure {error}")
            print(f"PASS {name}: {error}")
        else:
            raise RuntimeError(f"{name}: malformed ELF accepted")

    original = json.loads(CONFIG.read_text())
    for name, edits, message in (
        ("ram-256k", {"ram_bytes": "0x40000"}, "ram_bytes=0x40000"),
        ("ram-base", {"ram_base": "0x7ffff000"}, "ram_base=0x7ffff000"),
        ("status-address", {"test_tohost": "0x80001004"}, "test_tohost=0x80001004"),
    ):
        config = out / (name + ".json")
        config.write_text(json.dumps({**original, **edits}))
        dest = out / name
        command([sys.executable, "-B", BOARD, "--prep-only", "--board", "--config", config,
                 "--cross-compile", "not-a-real-compiler-", "--out", dest], ROOT,
                out / (name + ".log"), code=2, reason=f"default 128 KiB firmware layout: {message}")
        check(not dest.exists(), f"{name}: project produced before configuration validation")
        print(f"PASS formal board config rejected {message} before generating a project or invoking GCC")


def verify_project(board):
    p = json.loads((board / "provenance.json").read_text())
    check(p["gate_h"] == "BLOCKED" and p["firmware_variant"] == "board", "not a reviewable board variant")
    check(p["config"] == PREP["board_config"](board / p["config_source"]["path"]), "configuration changed")
    check(p["clock_period_ns"] == 20.0 and p["hex_words"] == 32768, "unexpected SDC or HEX depth")
    checks = {**p["inputs"], "firmware.hex": p["hex_sha256"], p["config_source"]["path"]: p["config_source"]["sha256"]}
    files = [entry["path"] for entry in p["systemverilog_files"]]
    check(files == [shlex.split(line)[3] for line in (board / "kv32_de25.qsf").read_text().splitlines()
                    if line.startswith("set_global_assignment -name SYSTEMVERILOG_FILE ")], "QSF source list changed")
    checks.update({entry["path"]: entry["sha256"] for entry in p["systemverilog_files"]})
    for name, checksum in checks.items():
        check(PREP["digest"](board / name) == checksum, f"prepared project digest mismatch: {name}")
    print(f"PASS provenance: {len(files)} verified QSF SV files, {len(checks)} source/input hashes, 50 MHz, DIV=434")
    return [(board / name).resolve() for name in files]


def simulate(board, out, sources):
    command(["verilator", "--version"], ROOT, out / "verilator.log")
    for kind in ("boot", "fabric"):
        top = f"kv32_de25_{kind}_tb"
        rtl = sources if kind == "boot" else [p for p in sources if p.name != "kv32_core.sv"]
        obj = out / ("obj-" + kind)
        command(["verilator", "--binary", "--assert", "--timing", "--timescale", "1ns/1ps",
                 "--x-initial", "unique", "--x-assign", "unique", "--top-module", top, "-j", "2",
                 "--Mdir", obj, "-I" + str(board / "generated"),
                 *rtl, ROOT / "sim" / (top + ".sv")], board, out / (kind + "-build.log"))
        command([obj / ("V" + top)], board, out / (kind + "-sim.log"), reason="PASS")
        if kind == "boot":
            command([obj / ("V" + top), "+verilator+rand+reset+2", "+verilator+seed+7"],
                    board, out / "boot-random.log", reason="PASS")


def synthesize(board, out, sources, image):
    docker = ["docker", "run", "--rm", "--pull=never", "--user", f"{os.getuid()}:{os.getgid()}",
              "-v", f"{ROOT}:/repo:ro", "-v", f"{board}:/board:ro", "-v", f"{out}:/out",
              "-w", "/board", image, "yosys"]
    command([*docker, "-V"], ROOT, out / "yosys.log")
    paths = " ".join("/repo/" + str(path.relative_to(ROOT)) if path.parent != board else "/board/" + path.name
                     for path in sources)
    reader = "read_slang --no-proc --single-unit --std 1800-2017 -DSYNTHESIS=1"
    top = "kv32_de25_top"
    command([*docker, "-Q", "-p", f"{reader} -I/board/generated --top {top} {paths}; "
             f"hierarchy -check -top {top}; proc -latches error; opt; memory -nomap; "
             "check -assert; scc -expect 0; select -assert-none t:*latch* t:*LATCH*; "
             "stat; write_json /out/board-memory.json"], ROOT, out / "board-synthesis.log")
    symbols = json.loads((out / "board-memory.json").read_text())["modules"][top]
    ram = symbols["cells"]["ram.mem"]
    params, enable = ram["parameters"], ram["connections"]["WR_EN"]
    fields = {k: int(params[k], 2) for k in ("WIDTH", "SIZE", "ABITS", "WR_PORTS", "RD_PORTS", "WR_CLK_ENABLE", "RD_CLK_ENABLE")}
    check(ram["type"] == "$mem_v2" and fields == {"WIDTH": 32, "SIZE": 32768, "ABITS": 15,
          "WR_PORTS": 1, "RD_PORTS": 1, "WR_CLK_ENABLE": 1, "RD_CLK_ENABLE": 1}, "unexpected RAM shape")
    check(len(set(enable[::8])) == 4 and all(enable[i:i+8] == [enable[i]] * 8 for i in range(0, 32, 8)),
          "RAM write enables are not four independently gated byte lanes")
    words = (board / "firmware.hex").read_text().splitlines()
    check(params["INIT"] == "".join(f"{int(value, 16):032b}" for value in reversed(words)), "RAM INIT differs from HEX")
    check(all(symbols["netnames"][name]["attributes"]["init"] == value for name, value in
              (("key_sync_q", "00"), ("release_q", "0000"))), "POR initializer missing in synthesized RTL")
    print(f"PASS generic board memory: {fields}; four byte enable lanes; 1048576 INIT bits match HEX; POR initializers preserved")

    cfg = json.loads((board / "generated" / "platform.json").read_text())
    cfg["ram_bytes"] = 0x40000
    invalid = out / "invalid-layout.json"
    invalid.write_text(json.dumps(cfg))
    command([sys.executable, "-B", ROOT / "tools" / "configure.py", "--viewer", "--viewer-dir", out / "invalid-gen",
             "--config", invalid], ROOT, out / "invalid-header.log")
    for name, arguments in (("layout", "-I/out/invalid-gen"),
                            ("depth", "-I/board/generated -G RAM_WORDS=16384")):
        command([*docker, "-Q", "-p", f"{reader} {arguments} --top {top} {paths}; hierarchy -check -top {top}"],
                ROOT, out / ("rejected-" + name + ".log"), code=None,
                reason="kv32_de25_requires_default_128KiB_layout_and_matching_RAM_WORDS")
        print(f"PASS synthesis rejected bypassed board {name} with the intended elaboration diagnostic")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="test strict image and board config, no external tools")
    parser.add_argument("--scratch-dir", type=Path, default=BUILD, help="parent of transient self-test output")
    parser.add_argument("--board-dir", type=Path, help="project produced by make fpga-prep")
    parser.add_argument("--out", type=Path, help="new feedback/artifact directory under build/")
    parser.add_argument("--synth", action="store_true", help="include board generic synthesis using existing container")
    parser.add_argument("--synth-only", action="store_true", help="run generic synthesis without Verilator")
    parser.add_argument("--eda-image", default="local/eda-tools:arm64")
    args = parser.parse_args()
    if not args.self_test and not args.board_dir:
        parser.error("specify --self-test and/or --board-dir")
    if args.board_dir and not args.out or (args.synth or args.synth_only) and not args.board_dir:
        parser.error("board verification needs --board-dir and a new --out")
    BUILD.mkdir(exist_ok=True)
    if args.out:
        out = args.out.resolve()
        if BUILD not in out.parents:
            parser.error("--out must be under build/")
        out.mkdir(parents=True)
        if args.self_test:
            self_test(out)
    elif args.self_test:
        scratch = args.scratch_dir.resolve()
        if scratch != BUILD and BUILD not in scratch.parents:
            parser.error("--scratch-dir must be under build/")
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            self_test(Path(tmp))
    if args.board_dir:
        board = args.board_dir.resolve()
        sources = verify_project(board)
        if not args.synth_only:
            simulate(board, out, sources)
        if args.synth or args.synth_only:
            synthesize(board, out, sources, args.eda_image)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError) as error:
        sys.exit(f"platform review error: {error}")
