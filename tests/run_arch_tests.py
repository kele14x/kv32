"""Run ACT4 self-checking ELFs on the KV32 Verilator simulator.

Each ELF is executed with kv32_sim. A test passes only when the simulator
reports a passing tohost store AND the UART console (decoded from the serial
pin by the C++ monitor) contains the ACT "TEST PASSED" summary line.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
# Must match arch-test/kv32-rv32ia/rvmodel_macros.h.
TOHOST = 0x80FFFF00
IRQ_CTRL = 0x80FFFF04
DEVIATIONS_PATH = ROOT / "arch-test" / "kv32-rv32ia" / "known-deviations.json"


def tool_version(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return (result.stdout or result.stderr).strip().splitlines()[0]


def run_one(sim, elf, out_dir, max_cycles, timeout):
    summary = out_dir / (elf.stem + ".summary.json")
    command = [str(sim), "--elf", str(elf), "--summary", str(summary), "--max-cycles", str(max_cycles),
               "--tohost", hex(TOHOST), "--irq-ctrl", hex(IRQ_CTRL)]
    result = {"test": elf.name, "status": "fail", "command": command}
    start = time.monotonic()
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        result["returncode"] = completed.returncode
        if not summary.is_file():
            result["error"] = "no simulator summary (assertion, crash or CLI error): " + completed.stderr.strip()[-400:]
            return result
        report = json.loads(summary.read_text())
        console = bytes(report.get("uart_decoded_bytes", [])).decode(errors="replace")
        result.update(outcome=report["outcome"], cycles=report["cycles"], retirements=report["retirements"],
                      console=console, message=report.get("message", ""))
        if report["outcome"] == "pass" and "TEST PASSED" in console:
            result["status"] = "pass"
        elif report["outcome"] == "pass":
            result["error"] = "tohost reported pass but the console has no TEST PASSED line"
        else:
            result["error"] = f"simulator outcome {report['outcome']}: {report.get('message', '')}"
    except subprocess.TimeoutExpired:
        result["error"] = f"host timeout after {timeout}s"
    except (OSError, ValueError, KeyError) as error:
        result["error"] = str(error)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim", type=Path, required=True)
    parser.add_argument("--elf-dir", type=Path, required=True, help="ACT $WORKDIR/<config>/elfs")
    parser.add_argument("--build-dir", type=Path, required=True, help="output directory under the repository's build/ directory")
    parser.add_argument("--max-cycles", type=int, default=50_000_000)
    parser.add_argument("--timeout", type=float, default=900.0, help="host timeout per ELF in seconds")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--filter", default="", help="only run ELFs whose name contains this text")
    parser.add_argument("--act-dir", type=Path, help="riscv-arch-test checkout, recorded in the results")
    parser.add_argument("--sail", type=Path, help="Sail executable, recorded in the results")
    args = parser.parse_args()
    build_dir = args.build_dir.resolve()
    if build_dir != ROOT / "build" and ROOT / "build" not in build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    elfs = sorted(p for p in args.elf_dir.rglob("*.elf") if not p.name.endswith(".sig.elf") and args.filter in p.name)
    if not elfs:
        parser.error(f"no ELFs found under {args.elf_dir}")
    deviations = {entry["test"]: entry for entry in json.loads(DEVIATIONS_PATH.read_text())["deviations"]}
    build_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="arch-", dir=build_dir))
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(lambda elf: run_one(args.sim.resolve(), elf, run_dir, args.max_cycles, args.timeout),
                                elfs))
    for r in results:
        entry = deviations.get(r["test"])
        if entry is None:
            continue
        if r["status"] == "pass":
            r["status"] = "fail"
            r["error"] = "listed known deviation now passes; remove it from known-deviations.json"
        else:
            r["status"] = "known-deviation"
            r["deviation_reason"] = entry["reason"]
    failed = [r for r in results if r["status"] not in ("pass", "known-deviation")]
    known = [r for r in results if r["status"] == "known-deviation"]
    report = {
        "schema_version": 1, "suite": "kv32-act4", "config": "arch-test/kv32-rv32ia",
        "sim": str(args.sim.resolve()), "elf_dir": str(args.elf_dir.resolve()),
        "act_commit": tool_version(["git", "-C", str(args.act_dir), "rev-parse", "HEAD"]) if args.act_dir else None,
        "sail": tool_version([str(args.sail), "--version"]) if args.sail else None,
        "gcc": tool_version(["riscv32-unknown-elf-gcc", "--version"]),
        "passed": sum(r["status"] == "pass" for r in results), "failed": len(failed),
        "known_deviations": [{"test": r["test"], "reason": r["deviation_reason"]} for r in known],
        "tests": results,
    }
    path = run_dir / "results.json"
    path.write_text(json.dumps(report, indent=2) + "\n")
    for r in failed:
        tail = (r.get("console") or "").strip().splitlines()[-6:]
        print(f"FAIL {r['test']}: {r.get('error', '')}")
        for line in tail:
            print("    " + line)
    for r in known:
        print(f"KNOWN DEVIATION {r['test']}: {r['deviation_reason'][:120]}")
    print(json.dumps({"results": str(path), "passed": report["passed"], "failed": report["failed"],
                      "known_deviations": len(known)}))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
