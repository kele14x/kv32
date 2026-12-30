"""Run pinned ACT4 self-checking ELFs with strict exit, tohost and UART contracts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import kv32_provenance as provenance

ROOT = provenance.ROOT
ACT_REVISION = "59bd6c22195d387e6036d31d61b3d0d1d6d8803e"
ACT_CHECKOUT = ROOT / "deps" / "riscv-arch-test"
ACT_CONFIG = ROOT / "arch-test" / "kv32-rv32ia"
# Must match rvmodel_macros.h.
TOHOST = 0x80FFFF00
IRQ_CTRL = 0x80FFFF04
DEVIATIONS_PATH = ACT_CONFIG / "known-deviations.json"
FAIL_RECORD = re.compile(
    r'RVCP-SUMMARY: TEST FAILED - Test File "(?P<file>[^"\n]+)"\n\n'
    r'RVCP: DEBUG INFORMATION FOLLOWS\n'
    r'RVCP: Test Info: "test: (?P<case>\d+); cg: (?P<group>\w+); cp: (?P<coverpoint>\w+); bin: (?P<bin>\w+)"\n'
    r'RVCP: Instruction: (?P<instruction>0x[0-9a-f]{8})\n'
    r'RVCP: Approximate address \(failure may be slightly after this\): (?P<address>0x[0-9a-f]{8})\n'
    r'RVCP: Register: (?P<register>x\d+)\n'
    r'RVCP: Bad Value:      (?P<actual>0x[0-9a-f]{8})\n'
    r'RVCP: Expected Value: (?P<expected>0x[0-9a-f]{8})\n'
    r'RVCP: END OF DEBUG INFORMATION'
)


def tool_version(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return next(iter((result.stdout or result.stderr).strip().splitlines()), None)


def pinned_archive_manifest(root, *, generated=False):
    """Prove archive contents against ACT's independent pinned Git tree, not KV32 HEAD."""
    if provenance.checkout_revision(ACT_CHECKOUT) != ACT_REVISION:
        raise ValueError("initialize the pinned ACT checkout to verify an ACT archive")
    tree = provenance.git(ACT_CHECKOUT, "ls-tree", "-rz", ACT_REVISION)
    files = {}
    for item in tree.rstrip(b"\0").split(b"\0"):
        entry, name = item.split(b"\t", 1)
        mode, kind, blob = entry.split()
        if kind != b"blob":  # gitlinks are pins in Git, not files from git archive.
            continue
        name = os.fsdecode(name)
        path = root / name
        if mode == b"120000":
            raw = os.fsencode(os.readlink(path))
        else:
            if not path.is_file() or path.is_symlink() or bool(path.stat().st_mode & 0o111) != (mode == b"100755"):
                raise ValueError(f"invalid ACT archive file: {name}")
            raw = path.read_bytes()
        if hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob.decode():
            raise ValueError(f"ACT archive file differs from pin: {name}")
        files[name] = hashlib.sha256(raw).hexdigest()
    actual = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink()}
    additions = actual - set(files)
    if set(files) - actual or any(not generated or not name.startswith("tests/") or not name.endswith(".S")
                                  or (root / name).is_symlink() for name in additions):
        raise ValueError("ACT archive has unexpected extra or missing files compared with the pin")
    manifest = {"schema_version": 1, "suite": "riscv-arch-test", "revision": ACT_REVISION, "files": files}
    if generated:
        manifest["generated_tests"] = {name: provenance.sha256(root / name) for name in sorted(additions)}
    return manifest


def act_identity(root, archive_manifest=None, *, generated=False):
    if archive_manifest is not None:
        actual = pinned_archive_manifest(root, generated=generated)
        additions = actual.pop("generated_tests", {})
        if provenance.read_json(archive_manifest) != actual:
            raise ValueError("ACT archive manifest mismatch")
        return {"kind": "verified archive", "revision": ACT_REVISION, "path": str(root),
                "manifest": str(archive_manifest), "manifest_sha256": provenance.sha256(archive_manifest),
                "generated_tests": additions}
    revision = provenance.checkout_revision(root)
    if revision != ACT_REVISION:
        raise ValueError(f"expected pinned ACT checkout {ACT_REVISION}, got {revision}")
    if provenance.git(root, "status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError(f"dirty ACT checkout: {root}; use the pinned source or a verified archive")
    return {"kind": "Git checkout", "revision": revision, "path": str(root)}


def classify(elf, returncode, report, deviation):
    if (type(report.get("cycles")) is not int or report["cycles"] <= 0 or
            type(report.get("retirements")) is not int or report["retirements"] <= 0):
        raise ValueError("missing or invalid ACT execution counters")
    raw = report["uart_decoded_bytes"]
    if not isinstance(raw, list) or any(type(byte) is not int or not 0 <= byte <= 255 for byte in raw):
        raise ValueError("invalid ACT decoded UART bytes")
    console = bytes(raw).decode("ascii")
    if (report.get("uart_tx_bytes") != raw or report.get("uart_pending") is not False or
            report.get("uart_frame_errors") != 0 or report.get("uart_aborted_frames") != 0):
        raise ValueError("ACT UART pin/time/frame evidence is inconsistent")
    tohost = report["tohost_value"]
    outcome = report["outcome"]
    if type(tohost) is not int:
        raise ValueError("invalid ACT tohost value")
    if returncode == 0:
        if outcome != "pass" or tohost != 1:
            raise ValueError(f"ACT PASS requires outcome=pass and tohost=1, got {outcome}, {tohost}")
        if console.strip("\r\n") != f'RVCP-SUMMARY: TEST PASSED - Test File "{elf.stem}.S"':
            raise ValueError("ACT PASS requires exactly the matching UART success record")
        if deviation is not None:
            raise ValueError("listed ACT known deviation unexpectedly passed; review the deviation")
        return {"status": "pass"}
    if returncode != 1 or outcome != "fail":
        raise ValueError(f"ACT process exit {returncode} / outcome={outcome} cannot be accepted")
    if deviation is None:
        raise ValueError(f"ACT guest failed with tohost={tohost}")
    if provenance.sha256(elf) != deviation["elf_sha256"]:
        raise ValueError("ACT known deviation ELF SHA-256 mismatch")
    if returncode != deviation["returncode"] or tohost != deviation["tohost_value"]:
        raise ValueError("ACT known deviation terminal exit/tohost mismatch")
    signature = FAIL_RECORD.fullmatch(console.strip("\r\n"))
    if signature is None or signature.groupdict() != deviation["failure_record"]:
        raise ValueError("ACT known deviation needs exactly one matching structured failure record")
    return {"status": "known-deviation", "failure_record": signature.groupdict(),
            "deviation_reason": deviation["reason"]}


def run_one(build, elf, out_dir, max_cycles, timeout, *, elf_sha256, deviation=None):
    summary = out_dir / (elf.stem + ".summary.json")
    command = [str(build.sim), "--elf", str(elf), "--summary", str(summary), "--max-cycles", str(max_cycles),
               "--tohost", hex(TOHOST), "--irq-ctrl", hex(IRQ_CTRL)]
    result = {"test": elf.name, "status": "fail", "command": command}
    start = time.monotonic()
    invocation = None
    try:
        invocation = provenance.Invocation(command, build)
        if invocation.elf_sha256 != elf_sha256:
            raise ValueError("ACT ELF differs from the selected input manifest")
        completed = subprocess.run(command, env=invocation.env, capture_output=True, text=True,
                                   timeout=timeout, check=False)
        (out_dir / (elf.stem + ".stdout.txt")).write_text(completed.stdout)
        (out_dir / (elf.stem + ".stderr.txt")).write_text(completed.stderr)
        result["returncode"] = completed.returncode
        report = invocation.validate(completed.returncode)
        result.update(outcome=report["outcome"], cycles=report["cycles"], retirements=report["retirements"],
                      tohost_value=report["tohost_value"], message=report.get("message", ""),
                      console=bytes(report["uart_decoded_bytes"]).decode(errors="replace"))
        result.update(classify(elf, completed.returncode, report, deviation))
    except subprocess.TimeoutExpired:
        result["error"] = f"host timeout after {timeout}s"
    except (OSError, ValueError, KeyError, TypeError) as error:
        result["error"] = str(error)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
        if invocation is not None:
            result["invocation"] = invocation.evidence()
    return result


def run(args):
    act = act_identity(args.act_dir.resolve(), args.act_archive_manifest, generated=args.elf_origin == "generated")
    build = provenance.load_build(args.sim, args.pipeline_version, build_dir=args.build_dir)
    cfg_path = ACT_CONFIG / "platform.json"
    if build.manifest["inputs"]["config_sha256"] != provenance.sha256(cfg_path):
        raise ValueError("ACT requires the ACT-specific platform configuration")
    elf_dir = args.elf_dir.resolve()
    elfs = sorted(p for p in elf_dir.rglob("*.elf") if not p.name.endswith(".sig.elf") and args.filter in p.name)
    if not elfs or len({p.name for p in elfs}) != len(elfs):
        raise ValueError(f"ACT needs a non-empty set of uniquely named ELFs under {elf_dir}")
    deviations = {entry["test"]: entry for entry in provenance.read_json(DEVIATIONS_PATH)["deviations"]}
    files = {p: provenance.sha256(p) for p in elfs}
    input_manifest = {"schema_version": 1, "act": act, "elf_dir": str(elf_dir), "filter": args.filter,
                      "elfs": {str(p.relative_to(elf_dir)): digest for p, digest in files.items()},
                      "test_config_files": {p.name: provenance.sha256(p) for p in ACT_CONFIG.iterdir() if p.is_file()},
                      "elf_origin": args.elf_origin, "elf_build_command": args.elf_build_command,
                      "sail": {"version": tool_version([str(args.sail), "--version"]), "sha256": provenance.sha256(args.sail)}
                      if args.sail else None, "gcc": tool_version([args.gcc, "--version"])}
    run_dir = Path(tempfile.mkdtemp(prefix="arch-", dir=args.build_dir))
    manifest_path = run_dir / "input-manifest.json"
    provenance.write_json(manifest_path, input_manifest)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(lambda elf: run_one(build, elf, run_dir, args.max_cycles, args.timeout,
                                                   elf_sha256=files[elf], deviation=deviations.get(elf.name)), elfs))
    failed = [r for r in results if r["status"] == "fail"]
    known = [r for r in results if r["status"] == "known-deviation"]
    report = {"schema_version": 2, "suite": "kv32-act4", "config": "arch-test/kv32-rv32ia",
              "run_directory": str(run_dir), "sim": str(build.sim), "elf_dir": str(elf_dir),
              "pipeline_version": build.pipeline_version, "build": build.evidence(),
              "act_commit": act["revision"], "input_manifest": str(manifest_path),
              "input_manifest_sha256": provenance.sha256(manifest_path),
              "passed": sum(r["status"] == "pass" for r in results), "failed": len(failed),
              "known_deviations": [{"test": r["test"], "reason": r["deviation_reason"]} for r in known],
              "tests": results}
    path = run_dir / "results.json"
    provenance.write_json(path, report)
    provenance.seal_regression_results(path)
    for r in failed:
        print(f"FAIL {r['test']}: {r.get('error', '')}")
    for r in known:
        print(f"XFAIL {r['test']}: {r['deviation_reason']}")
    print(json.dumps({"results": str(path), "passed": report["passed"], "failed": report["failed"],
                      "known_deviations": len(known)}))
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim", type=Path)
    parser.add_argument("--pipeline-version", type=int, choices=(2,))
    parser.add_argument("--elf-dir", type=Path, help="ACT $WORKDIR/<config>/elfs")
    parser.add_argument("--build-dir", type=Path, required=True, help="simulator build directory under build/")
    parser.add_argument("--max-cycles", type=int, default=50_000_000)
    parser.add_argument("--timeout", type=float, default=900.0, help="host timeout per ELF in seconds")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--filter", default="", help="only run ELFs whose name contains this text")
    parser.add_argument("--act-dir", type=Path, required=True, help="pinned ACT checkout or verified archive root")
    parser.add_argument("--act-archive-manifest", type=Path)
    parser.add_argument("--write-act-archive-manifest", type=Path, help="verify a pristine archive and write its manifest, then exit")
    parser.add_argument("--elf-origin", choices=("reused", "generated"), default="reused")
    parser.add_argument("--elf-build-command", help="actual generation command for freshly generated ELFs")
    parser.add_argument("--sail", type=Path, help="Sail executable used for ELF generation")
    parser.add_argument("--gcc", default="riscv32-unknown-elf-gcc")
    args = parser.parse_args()
    args.build_dir = args.build_dir.resolve()
    if args.build_dir != ROOT / "build" and ROOT / "build" not in args.build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    try:
        if args.write_act_archive_manifest is not None:
            path = args.write_act_archive_manifest.resolve()
            if ROOT / "build" not in path.parents:
                raise ValueError("archive manifest output must be under the repository's build/ directory")
            provenance.write_json(path, pinned_archive_manifest(args.act_dir.resolve()))
            return 0
        if args.sim is None or args.elf_dir is None or args.pipeline_version != 2:
            parser.error("ACT execution requires --sim, --elf-dir and explicit --pipeline-version 2")
        if args.jobs <= 0 or args.max_cycles <= 0 or not 0 < args.timeout < float("inf"):
            parser.error("invalid cycle/timeout/jobs limits")
        if args.elf_origin == "generated" and (not args.elf_build_command or not args.sail):
            parser.error("generated ACT ELFs require --elf-build-command and --sail")
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(2, f"ACT: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
