"""Build and run pinned upstream riscv-tests ISA programs on Verilator."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import kv32_provenance as provenance
from run_arch_tests import elf_fingerprint, execution_evidence, register_elf, tool_identity

ROOT = provenance.ROOT
REVISION = "61d7d4863db26c864aeeb84c8381b614b762085e"
ENV_REVISION = "6de71edb142be36319e380ce782c3d1830c65d68"
GROUPS = ("rv32ui", "rv32ua", "rv32uc", "rv32mi")
EXCLUSIONS = {
    "rv32ui-p-fence_i": "Zifencei is not implemented.",
    "rv32ui-p-ma_data": "Requires successful misaligned data accesses; KV32 traps on misalignment.",
    "rv32mi-p-breakpoint": "Requires debug trigger CSRs (tselect/tdata1/tdata2), which KV32 does not implement.",
    "rv32mi-p-zicntr": "Requires user counter aliases (cycle/instret and high halves), which KV32 does not implement.",
    "rv32mi-p-pmpaddr": "PMP is not implemented.",
}


def output(command):
    return subprocess.check_output(command, text=True, stderr=subprocess.STDOUT, timeout=30).strip()


def test_names(source, group):
    fragment = (source / "isa" / group / "Makefrag").read_text().replace("\\\n", " ")
    match = re.search(rf"^{group}_sc_tests\s*=\s*([^\n]+)", fragment, re.MULTILINE)
    if match is None:
        raise ValueError(f"missing {group}_sc_tests in upstream Makefrag")
    names = match.group(1).split()
    if not names or any(not re.fullmatch(r"[a-z0-9_-]+", name) for name in names):
        raise ValueError(f"invalid upstream test list for {group}")
    return names


def tohost_address(nm, elf):
    symbols = [line.split() for line in output([str(nm), "--defined-only", str(elf)]).splitlines()]
    addresses = [int(fields[0], 16) for fields in symbols if len(fields) == 3 and fields[2] == "tohost"]
    if len(addresses) != 1 or addresses[0] & 3:
        raise ValueError(f"missing or unaligned tohost symbol in {elf}")
    return addresses[0]


def checked_source(source):
    if not source.is_dir():
        raise ValueError("missing upstream checkout; run make riscv-tests-fetch first")
    revision = provenance.checkout_revision(source)
    env_revision = provenance.checkout_revision(source / "env")
    if (revision, env_revision) != (REVISION, ENV_REVISION):
        raise ValueError(f"expected riscv-tests {REVISION} and env {ENV_REVISION}; initialize the pinned checkout")
    for checkout in (source, source / "env"):
        if output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=normal"]):
            raise ValueError(f"dirty upstream checkout: {checkout}; pinned tests must be unmodified")
    return revision, env_revision


def inventory(source):
    tests = {}
    for group in GROUPS:
        for name in test_names(source, group):
            test = f"{group}-p-{name}"
            if test in tests:
                raise ValueError(f"duplicate pinned upstream test: {test}")
            src = source / "isa" / group / (name + ".S")
            tests[test] = {"test": test, "group": group, "source": str(src),
                           "source_sha256": provenance.sha256(src)}
    unknown = set(EXCLUSIONS) - tests.keys()
    if unknown:
        raise ValueError("exclusions absent from pinned suite: " + ", ".join(sorted(unknown)))
    return tests


def compile_command(compiler, source, entry, elf):
    march = "rv32iac_zicsr" if entry["group"] == "rv32uc" else "rv32ia_zicsr"
    return [str(compiler), "-fno-pie", "-no-pie", "-nostartfiles", "-march=" + march,
            "-mabi=ilp32", "-mcmodel=medany", "-mno-relax", "-nostdlib", "-static",
            "-Wl,--no-relax", "-I" + str(source / "env" / "p"),
            "-I" + str(source / "isa" / "macros" / "scalar"),
            "-Wl,-T," + str(source / "env" / "p" / "link.ld"), entry["source"], "-o", str(elf)]


def build(args):
    source = args.riscv_tests_dir.resolve()
    revision, env_revision = checked_source(source)
    compiler = args.gcc
    linker_name = output([str(compiler), "-print-prog-name=ld"])
    linker = shutil.which(linker_name)
    if linker is None:
        raise ValueError(f"cannot find linker {linker_name}")
    suite_dir = args.build_dir / "riscv-tests"
    suite_dir.mkdir(parents=True, exist_ok=True)
    compiled = Path(tempfile.mkdtemp(prefix="compile-", dir=suite_dir))
    elf_dir = compiled / "elfs"
    elf_dir.mkdir()
    tools = {name: tool_identity(command) for name, command in (("gcc", compiler), ("ld", linker), ("nm", args.nm))}
    if any(not tool or not tool["version"] for tool in tools.values()):
        raise ValueError("cannot identify upstream GCC, linker or nm tools")
    tests = list(inventory(source).values())
    seen = {}
    for entry in tests:
        test = entry["test"]
        if test in EXCLUSIONS:
            entry.update(status="skip", reason=EXCLUSIONS[test])
            continue
        elf = elf_dir / (test + ".elf")
        command = compile_command(compiler, source, entry, elf)
        entry.update(command=command, elf=str(elf))
        completed = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        (elf_dir / (test + ".build.log")).write_text(completed.stdout + completed.stderr)
        if completed.returncode:
            entry.update(status="build-fail", error=completed.stderr.strip())
        else:
            image = elf_fingerprint(elf)
            register_elf(seen, test, image)
            entry.update(status="built", tohost=tohost_address(tools["nm"]["path"], elf),
                         elf_sha256=image["raw_sha256"], payload_sha256=image["payload_sha256"])
    report = {"schema_version": 3, "suite": "kv32-riscv-tests", "revision": revision,
              "compile_directory": str(compiled), "tools": tools, "compiler_command": str(compiler),
              "builder_sha256": provenance.sha256(Path(__file__)),
              "env_revision": env_revision, "source": str(source), "groups": list(GROUPS),
              "environment": "upstream env/p, executed in KV32's machine-only mode",
              "coverage_notes": ["U/S-dependent branches in machine tests are feature-detected and skipped upstream.",
                                 "scall uses env/p's ECALL interception; it does not check the local handler's mepc assertions."],
              "compiler_type": "gcc",
              "compiler": output([str(compiler), "--version"]).splitlines()[0],
              "linker": output([linker, "--version"]), "tests": tests}
    provenance.write_json(compiled / "manifest.json", report)
    manifest = suite_dir / "manifest.json"
    staged = suite_dir / (compiled.name + ".manifest.json")
    provenance.write_json(staged, report)
    staged.replace(manifest)
    failed = [entry for entry in tests if entry["status"] == "build-fail"]
    for entry in failed:
        print(f"BUILD FAIL {entry['test']}: {entry['error']}")
    print(json.dumps({"manifest": str(manifest), "built": sum(e["status"] == "built" for e in tests),
                      "skipped": sum(e["status"] == "skip" for e in tests), "failed": len(failed)}))
    return int(bool(failed))


def run_one(build_identity, entry, run_dir, max_cycles, timeout, seed=1, req_stall=0, rsp_stall=0):
    name = entry["test"]
    summary = run_dir / (name + ".summary.json")
    command = [str(build_identity.sim), "--elf", entry["elf"], "--summary", str(summary),
               "--tohost", hex(entry["tohost"]), "--max-cycles", str(max_cycles),
               "--seed", str(seed), "--req-stall", str(req_stall), "--rsp-stall", str(rsp_stall)]
    result = {"test": name, "group": entry["group"], "status": "fail", "command": command}
    start = time.monotonic()
    invocation = None
    try:
        invocation = provenance.Invocation(command, build_identity)
        if invocation.elf_sha256 != entry["elf_sha256"]:
            raise ValueError("riscv-tests ELF differs from the selected build manifest")
        completed = subprocess.run(command, env=invocation.env, capture_output=True, text=True,
                                   timeout=timeout, check=False)
        (run_dir / (name + ".stdout.txt")).write_text(completed.stdout)
        (run_dir / (name + ".stderr.txt")).write_text(completed.stderr)
        result["returncode"] = completed.returncode
        report = invocation.validate(completed.returncode)
        result["summary"] = report
        execution_evidence(report, max_cycles)
        if completed.returncode == 0 and report["outcome"] == "pass" and report["tohost_value"] == 1:
            result["status"] = "pass"
        else:
            result["error"] = (f"simulator outcome {report.get('outcome')}, exit {completed.returncode}, "
                               f"tohost {report.get('tohost_value')}: {report.get('message', '')}")
    except subprocess.TimeoutExpired:
        result["error"] = f"host timeout after {timeout}s"
    except (OSError, ValueError, KeyError, TypeError) as error:
        result["error"] = str(error)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
        if invocation is not None:
            result["invocation"] = invocation.evidence()
    return result


def validate_inputs(manifest, build_dir, manifest_hash):
    if (manifest["schema_version"] != 3 or manifest["suite"] != "kv32-riscv-tests"
            or manifest["revision"] != REVISION or manifest["env_revision"] != ENV_REVISION):
        raise ValueError("manifest does not match the pinned riscv-tests suite with source and ELF fingerprints")
    source = Path(manifest["source"])
    if source != source.resolve():
        raise ValueError("manifest upstream source must be an absolute canonical path")
    checked_source(source)
    expected = inventory(source)
    entries = manifest["tests"]
    names = [entry["test"] for entry in entries]
    if names != list(expected):
        raise ValueError("manifest test inventory differs from pinned upstream Makefrags (missing, extra or duplicate name)")
    compiled = Path(manifest["compile_directory"])
    if (compiled != compiled.resolve() or compiled.parent != build_dir / "riscv-tests"
            or not compiled.name.startswith("compile-")):
        raise ValueError("manifest compile directory is not from the selected upstream build")
    nm = manifest["tools"]["nm"]
    seen = {}
    elfs = []
    for entry in entries:
        test = entry["test"]
        if any(entry.get(key) != value for key, value in expected[test].items()):
            raise ValueError(f"riscv-tests source/name binding mismatch: {test}")
        registered = EXCLUSIONS.get(test)
        if (entry["status"] == "skip") != (registered is not None) or (registered and entry.get("reason") != registered):
            raise ValueError(f"unregistered riscv-tests exclusion: {test}")
        if entry["status"] == "skip":
            continue
        if entry["status"] != "built":
            raise ValueError(f"manifest contains build failures; rebuild the suite: {test}")
        elf = compiled / "elfs" / (test + ".elf")
        if (entry["elf"] != str(elf) or elf.resolve() != elf or
                entry["command"] != compile_command(manifest["compiler_command"], source, entry, elf)):
            raise ValueError(f"riscv-tests ELF path or compile command does not bind to test {test}")
        image = elf_fingerprint(elf)
        if (image["raw_sha256"], image["payload_sha256"]) != (entry["elf_sha256"], entry["payload_sha256"]):
            raise ValueError(f"riscv-tests ELF differs from the selected build manifest: {test}")
        register_elf(seen, test, image)
        elfs.append((elf, entry))
    if provenance.sha256(compiled / "manifest.json") != manifest_hash:
        raise ValueError("upstream manifest differs from the original compile manifest")
    nm_path = Path(nm["path"])
    if nm_path != nm_path.resolve() or provenance.sha256(nm_path) != nm["sha256"]:
        raise ValueError("upstream nm differs from the compile manifest")
    for elf, entry in elfs:
        if type(entry["tohost"]) is not int or entry["tohost"] != tohost_address(nm_path, elf):
            raise ValueError(f"riscv-tests tohost symbol binding mismatch: {entry['test']}")
    return entries


def run(args):
    manifest_path = args.manifest.resolve()
    manifest_hash = provenance.sha256(manifest_path)
    manifest = provenance.read_json(manifest_path)
    entries = [entry for entry in validate_inputs(manifest, args.build_dir, manifest_hash)
               if args.filter in entry["test"]]
    if not any(entry["status"] == "built" for entry in entries):
        raise ValueError("no built tests match the filter; run make riscv-tests-elfs first")
    build_identity = provenance.load_build(args.sim, args.pipeline_version, build_dir=args.build_dir)
    args.build_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="riscv-tests-", dir=args.build_dir))
    input_manifest = run_dir / "input-manifest.json"
    with input_manifest.open("xb") as stream:
        stream.write(manifest_path.read_bytes())
    if manifest_hash != provenance.sha256(input_manifest):
        raise ValueError("riscv-tests manifest changed while opening the run")
    built = [entry for entry in entries if entry["status"] == "built"]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(lambda entry: run_one(build_identity, entry, run_dir, args.max_cycles,
                                                     args.timeout, args.seed, args.req_stall, args.rsp_stall), built))
    results += [entry for entry in entries if entry["status"] == "skip"]
    results.sort(key=lambda entry: entry["test"])
    failed = [entry for entry in results if entry["status"] == "fail"]
    report = {key: value for key, value in manifest.items() if key != "tests"}
    report.update(sim=str(build_identity.sim), filter=args.filter, pipeline_version=build_identity.pipeline_version,
                  build=build_identity.evidence(), run_directory=str(run_dir),
                  runner_sha256=provenance.sha256(Path(__file__)),
                  evidence_checker_sha256=provenance.sha256(Path(__file__).with_name("run_arch_tests.py")),
                  input_manifest=str(input_manifest), input_manifest_sha256=manifest_hash,
                  max_cycles=args.max_cycles, timeout=args.timeout,
                  seed=args.seed, req_stall=args.req_stall, rsp_stall=args.rsp_stall,
                  passed=sum(entry["status"] == "pass" for entry in results), failed=len(failed),
                  skipped=sum(entry["status"] == "skip" for entry in results), tests=results)
    path = run_dir / "results.json"
    provenance.write_json(path, report)
    provenance.seal_regression_results(path)
    for entry in results:
        if entry["status"] == "skip":
            print(f"SKIP {entry['test']}: {entry['reason']}")
        elif entry["status"] == "fail":
            print(f"FAIL {entry['test']}: {entry['error']}")
    print(json.dumps({"results": str(path), "passed": report["passed"],
                      "failed": report["failed"], "skipped": report["skipped"]}))
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="compile the pinned physical ISA tests")
    build_parser.add_argument("--riscv-tests-dir", type=Path, default=ROOT / "deps" / "riscv-tests")
    build_parser.add_argument("--gcc", type=Path, default=Path("riscv32-unknown-elf-gcc"),
                              help="GNU bare-metal cross compiler")
    build_parser.add_argument("--nm", type=Path, default=Path("riscv32-unknown-elf-nm"))
    run_parser = commands.add_parser("run", help="execute tests from the build manifest")
    run_parser.add_argument("--manifest", type=Path, required=True)
    run_parser.add_argument("--sim", type=Path, required=True)
    run_parser.add_argument("--pipeline-version", type=int, choices=(2,), required=True)
    run_parser.add_argument("--max-cycles", type=int, default=2_000_000)
    run_parser.add_argument("--timeout", type=float, default=120.0)
    run_parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    run_parser.add_argument("--filter", default="")
    run_parser.add_argument("--seed", type=int, default=1)
    run_parser.add_argument("--req-stall", type=int, default=0)
    run_parser.add_argument("--rsp-stall", type=int, default=0)
    for subparser in (build_parser, run_parser):
        subparser.add_argument("--build-dir", type=Path, required=True)
    args = parser.parse_args()
    args.build_dir = args.build_dir.resolve()
    if args.build_dir != ROOT / "build" and ROOT / "build" not in args.build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    if args.command == "run":
        if not 0 < args.max_cycles < 1 << 64:
            parser.error("--max-cycles must be a positive uint64")
        if not 0 < args.timeout < float("inf"):
            parser.error("--timeout must be finite and positive")
        if args.jobs <= 0:
            parser.error("--jobs must be positive")
        for key, bits in (("seed", 64), ("req_stall", 32), ("rsp_stall", 32)):
            if not 0 <= getattr(args, key) < 1 << bits:
                parser.error(f"--{key.replace('_', '-')} must be uint{bits}")
    try:
        return build(args) if args.command == "build" else run(args)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(2, f"riscv-tests: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
