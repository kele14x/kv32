"""Run pinned ACT4 self-checking ELFs with strict exit, tohost and UART contracts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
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


def execution_evidence(report, max_cycles):
    cycles = report.get("cycles")
    retirements = report.get("retirements")
    if type(cycles) is not int or not 0 < cycles <= max_cycles:
        raise ValueError("invalid execution cycles (must be positive and within the cycle limit)")
    if type(retirements) is not int or not 0 < retirements <= cycles:
        raise ValueError("invalid execution retirements (must be positive and no more than cycles)")
    tohost = report.get("tohost_value")
    if type(tohost) is not int or not 0 <= tohost < 1 << 32:
        raise ValueError("invalid tohost value (must be an unsigned 32-bit integer)")
    decoded, tx = (report.get(key) for key in ("uart_decoded_bytes", "uart_tx_bytes"))
    for raw in (decoded, tx):
        if not isinstance(raw, list) or any(type(byte) is not int or not 0 <= byte <= 255 for byte in raw):
            raise ValueError("invalid UART bytes (must be lists of unsigned 8-bit integers)")
    for key, expected in (("uart_completed_frames", len(decoded)), ("uart_frame_errors", 0),
                          ("uart_aborted_frames", 0)):
        value = report.get(key)
        if type(value) is not int or value != expected:
            raise ValueError(f"invalid UART {key}: expected {expected}, got {value!r}")
    if tx != decoded or report.get("uart_pending") is not False:
        raise ValueError("inconsistent UART transmit/decode bytes or pending frame")
    return bytes(decoded)


def elf_fingerprint(path):
    """Describe a KV32 ELF32 RISC-V executable without changing the waiver identity."""
    with path.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if not 52 <= len(raw) <= 16 * 1024 * 1024 or raw[:7] != b"\x7fELF\x01\x01\x01":
        raise ValueError(f"expected a bounded ELF32 little-endian v1 image: {path}")
    etype, machine, version, entry, phoff, _, flags, ehsize, phsize, phnum, *_ = struct.unpack_from(
        "<HHIIIIIHHHHHH", raw, 16)
    if (etype, machine, version, ehsize, phsize) != (2, 243, 1, 52, 32):
        raise ValueError(f"expected an ELF32 RISC-V executable: {path}")
    if not 0 < phnum < 0xffff or phoff < ehsize or phoff + phnum * phsize > len(raw):
        raise ValueError(f"invalid ELF program header table: {path}")
    segments = []
    total_memsz = 0
    for index in range(phnum):
        kind, offset, vaddr, paddr, filesz, memsz, perms, align = struct.unpack_from(
            "<8I", raw, phoff + index * phsize)
        if kind != 1:
            continue
        total_memsz += memsz
        if (filesz > memsz or offset + filesz > len(raw) or paddr + memsz > 1 << 32
                or total_memsz > 16 * 1024 * 1024):
            raise ValueError(f"invalid or oversized ELF PT_LOAD #{index}: {path}")
        data = raw[offset:offset + filesz]
        bss = memsz - filesz
        loaded = hashlib.sha256(data)
        zeros = bytes(min(bss, 64 * 1024))
        for position in range(0, bss, 64 * 1024):
            loaded.update(zeros[:min(bss - position, len(zeros))])
        segments.append({"program_header_index": index, "file_offset": offset,
                         "virtual_address": vaddr, "physical_address": paddr,
                         "file_size": filesz, "memory_size": memsz, "flags": perms,
                         "alignment": align, "zero_fill_bytes": bss,
                         "file_bytes_sha256": hashlib.sha256(data).hexdigest(),
                         "loaded_bytes_sha256": loaded.hexdigest()})
    if not segments:
        raise ValueError(f"ELF has no PT_LOAD segments: {path}")
    header = {"elf_class": 32, "byte_order": "little", "machine": machine, "type": etype,
              "version": version, "entry": entry, "flags": flags,
              "os_abi": raw[7], "abi_version": raw[8]}
    ordered_loads = [{k: v for k, v in s.items() if k not in ("file_offset", "program_header_index")}
                     for s in segments]
    # Duplicate check ignores file layout, metadata, and BSS representation. Neither
    # digest can substitute for an exact raw ELF SHA-256 when applying a waiver.
    mapped = sorted((s["physical_address"], s["memory_size"], s["loaded_bytes_sha256"])
                    for s in segments if s["memory_size"])
    return {"raw_sha256": hashlib.sha256(raw).hexdigest(), "header": header, "load_segments": segments,
            "ordered_load_sha256": provenance.digest_json({"header": header, "segments": ordered_loads}),
            "payload_sha256": provenance.digest_json({"entry": entry, "segments": mapped})}


def register_elf(seen, name, image):
    for key in ("raw_sha256", "payload_sha256"):
        identity = key, image[key]
        if identity in seen:
            raise ValueError(f"duplicate ELF image ({key}): {seen[identity]} and {name}")
        seen[identity] = name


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


def config_identity():
    return {p.name: provenance.sha256(p) for p in sorted(ACT_CONFIG.iterdir()) if p.is_file()}


def act_identity(root, archive_manifest=None, *, generated=False):
    if archive_manifest is not None:
        actual = pinned_archive_manifest(root, generated=generated)
        additions = actual.pop("generated_tests", {})
        recorded = provenance.read_json(archive_manifest)
        config_at_archive = recorded.pop("test_config_files", None)
        if recorded != actual:
            raise ValueError("ACT archive manifest mismatch")
        if config_at_archive is not None and config_at_archive != config_identity():
            raise ValueError("ACT configuration changed after the source archive was prepared")
        return {"kind": "verified archive", "revision": ACT_REVISION, "path": str(root),
                "manifest": str(archive_manifest), "manifest_sha256": provenance.sha256(archive_manifest),
                "config_at_archive": config_at_archive, "generated_tests": additions}
    revision = provenance.checkout_revision(root)
    if revision != ACT_REVISION:
        raise ValueError(f"expected pinned ACT checkout {ACT_REVISION}, got {revision}")
    if provenance.git(root, "status", "--porcelain", "--untracked-files=normal").strip():
        raise ValueError(f"dirty ACT checkout: {root}; use the pinned source or a verified archive")
    return {"kind": "Git checkout", "revision": revision, "path": str(root)}


def classify(elf, returncode, report, deviation):
    console = execution_evidence(report, report["max_cycles"]).decode("ascii").strip("\r\n")
    tohost = report["tohost_value"]
    outcome = report["outcome"]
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
        console = execution_evidence(report, max_cycles).decode("ascii")
        result.update(outcome=report["outcome"], cycles=report["cycles"], retirements=report["retirements"],
                      tohost_value=report["tohost_value"], message=report.get("message", ""), console=console)
        observed = FAIL_RECORD.fullmatch(console.strip("\r\n"))
        if observed is not None:
            result["observed_failure_record"] = observed.groupdict()
        if deviation is not None:
            result["registered_identity_check"] = {
                "raw_elf_sha256": {"expected": deviation["elf_sha256"], "actual": elf_sha256},
                "returncode": {"expected": deviation["returncode"], "actual": completed.returncode},
                "tohost_value": {"expected": deviation["tohost_value"], "actual": report["tohost_value"]},
                "failure_record": {"expected": deviation["failure_record"],
                                   "actual": result.get("observed_failure_record")},
            }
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


def selected_images(elf_dir, act_dir, image_filter):
    cases = {}
    names = set()
    seen = {}
    for elf in sorted(elf_dir.rglob("*.elf")):
        if elf.name.endswith(".sig.elf"):
            continue
        relative = elf.relative_to(elf_dir)
        if elf.name in names or elf.resolve() != elf or not re.fullmatch(r"[a-zA-Z0-9_.-]+\.elf", elf.name):
            raise ValueError(f"ACT needs uniquely named, non-symlink ELF files: {relative}")
        names.add(elf.name)
        candidates = [relative.with_suffix(suffix) for suffix in (".S", ".c")]
        sources = [act_dir / "tests" / name for name in candidates if (act_dir / "tests" / name).is_file()]
        if len(sources) != 1 or sources[0].resolve() != sources[0]:
            raise ValueError(f"ACT ELF has no unique matching ACT test source: {relative}")
        src, = sources
        image = elf_fingerprint(elf)
        register_elf(seen, str(relative), image)
        if image_filter in elf.name:
            cases[elf] = {"source": str(src.relative_to(act_dir)), "source_sha256": provenance.sha256(src),
                          "image": image}
    if not cases:
        raise ValueError(f"no ACT ELF matches the filter under {elf_dir}")
    return cases


def tool_identity(command):
    executable = shutil.which(str(command))
    if executable is None:
        return None
    path = Path(executable).resolve()
    return {"path": str(path), "version": tool_version([str(path), "--version"]),
            "sha256": provenance.sha256(path)}


def run(args):
    act_dir = args.act_dir.resolve()
    act = act_identity(act_dir, args.act_archive_manifest, generated=args.elf_origin == "generated")
    build = provenance.load_build(args.sim, args.pipeline_version, build_dir=args.build_dir)
    cfg_path = ACT_CONFIG / "platform.json"
    if build.manifest["inputs"]["config_sha256"] != provenance.sha256(cfg_path):
        raise ValueError("ACT requires the ACT-specific platform configuration")
    elf_dir = args.elf_dir.resolve()
    cases = selected_images(elf_dir, act_dir, args.filter)
    records = provenance.read_json(DEVIATIONS_PATH)["deviations"]
    deviations = {entry["test"]: entry for entry in records}
    if len(deviations) != len(records):
        raise ValueError("duplicate ACT known deviation names")
    sail = tool_identity(args.sail) if args.sail else None
    gcc = tool_identity(args.gcc)
    if args.elf_origin == "generated" and (not sail or not sail["version"] or not gcc or not gcc["version"]):
        raise ValueError("cannot identify ACT generation tools")
    input_manifest = {"schema_version": 2, "act": act, "elf_dir": str(elf_dir), "filter": args.filter,
                      "elfs": {str(p.relative_to(elf_dir)): case["image"]["raw_sha256"] for p, case in cases.items()},
                      "cases": {str(p.relative_to(elf_dir)): case for p, case in cases.items()},
                      "test_config_files": config_identity(), "test_config_directory": str(ACT_CONFIG),
                      "elf_origin": args.elf_origin, "elf_build_command": args.elf_build_command,
                      "elf_build_cwd": str(act_dir) if args.elf_origin == "generated" else None,
                      "runner_sha256": provenance.sha256(Path(__file__)),
                      "sail": sail, "gcc": gcc}
    run_dir = Path(tempfile.mkdtemp(prefix="arch-", dir=args.build_dir))
    manifest_path = run_dir / "input-manifest.json"
    provenance.write_json(manifest_path, input_manifest)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(lambda elf: run_one(build, elf, run_dir, args.max_cycles, args.timeout,
                                                   elf_sha256=cases[elf]["image"]["raw_sha256"],
                                                   deviation=deviations.get(elf.name)), cases))
    for elf, result in zip(cases, results):
        result["input_case"] = str(elf.relative_to(elf_dir))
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
    parser.add_argument("--build-dir", type=Path, help="simulator build directory under build/")
    parser.add_argument("--fingerprint-elf", type=Path, action="append", help="print read-only ELF diagnostics and exit")
    parser.add_argument("--max-cycles", type=int, default=50_000_000)
    parser.add_argument("--timeout", type=float, default=900.0, help="host timeout per ELF in seconds")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--filter", default="", help="only run ELFs whose name contains this text")
    parser.add_argument("--act-dir", type=Path, help="pinned ACT checkout or verified archive root")
    parser.add_argument("--act-archive-manifest", type=Path)
    parser.add_argument("--write-act-archive-manifest", type=Path, help="verify a pristine archive and write its manifest, then exit")
    parser.add_argument("--elf-origin", choices=("reused", "generated"), default="reused")
    parser.add_argument("--elf-build-command", help="actual generation command for freshly generated ELFs")
    parser.add_argument("--sail", type=Path, help="Sail executable used for ELF generation")
    parser.add_argument("--gcc", default="riscv32-unknown-elf-gcc")
    args = parser.parse_args()
    if args.fingerprint_elf:
        try:
            print(json.dumps({str(path): elf_fingerprint(path) for path in args.fingerprint_elf}, indent=2))
            return 0
        except (OSError, ValueError) as error:
            parser.exit(2, f"ACT: {error}\n")
    if args.build_dir is None or args.act_dir is None:
        parser.error("ACT generation or execution requires --build-dir and --act-dir")
    args.build_dir = args.build_dir.resolve()
    if args.build_dir != ROOT / "build" and ROOT / "build" not in args.build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    try:
        if args.write_act_archive_manifest is not None:
            path = args.write_act_archive_manifest.resolve()
            if ROOT / "build" not in path.parents:
                raise ValueError("archive manifest output must be under the repository's build/ directory")
            manifest = pinned_archive_manifest(args.act_dir.resolve())
            manifest["test_config_files"] = config_identity()
            provenance.write_json(path, manifest)
            return 0
        if args.sim is None or args.elf_dir is None or args.pipeline_version != 2:
            parser.error("ACT execution requires --sim, --elf-dir and explicit --pipeline-version 2")
        if not 0 < args.max_cycles < 1 << 64:
            parser.error("--max-cycles must be a positive uint64")
        if not 0 < args.timeout < float("inf"):
            parser.error("--timeout must be finite and positive")
        if args.jobs <= 0:
            parser.error("--jobs must be positive")
        if args.elf_origin == "generated" and (not args.elf_build_command or not args.sail):
            parser.error("generated ACT ELFs require --elf-build-command and --sail")
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(2, f"ACT: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
