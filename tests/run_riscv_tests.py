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


def build(args):
    source = args.riscv_tests_dir.resolve()
    if not source.is_dir():
        raise ValueError("missing upstream checkout; run make riscv-tests-fetch first")
    revision = provenance.checkout_revision(source)
    env_revision = provenance.checkout_revision(source / "env")
    if (revision, env_revision) != (REVISION, ENV_REVISION):
        raise ValueError(f"expected riscv-tests {REVISION} and env {ENV_REVISION}; initialize the pinned checkout")
    for checkout in (source, source / "env"):
        if output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=normal"]):
            raise ValueError(f"dirty upstream checkout: {checkout}; pinned tests must be unmodified")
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
    tests = []
    for group in GROUPS:
        march = "rv32iac_zicsr" if group == "rv32uc" else "rv32ia_zicsr"
        for name in test_names(source, group):
            test = f"{group}-p-{name}"
            entry = {"test": test, "group": group}
            tests.append(entry)
            if test in EXCLUSIONS:
                entry.update(status="skip", reason=EXCLUSIONS[test])
                continue
            elf = elf_dir / (test + ".elf")
            command = [str(compiler), "-fno-pie", "-no-pie", "-nostartfiles", "-march=" + march,
                       "-mabi=ilp32", "-mcmodel=medany", "-mno-relax", "-nostdlib", "-static",
                       "-Wl,--no-relax", "-I" + str(source / "env" / "p"),
                       "-I" + str(source / "isa" / "macros" / "scalar"),
                       "-Wl,-T," + str(source / "env" / "p" / "link.ld"),
                       str(source / "isa" / group / (name + ".S")), "-o", str(elf)]
            entry.update(command=command, elf=str(elf))
            completed = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
            (elf_dir / (test + ".build.log")).write_text(completed.stdout + completed.stderr)
            if completed.returncode:
                entry.update(status="build-fail", error=completed.stderr.strip())
            else:
                entry.update(status="built", tohost=tohost_address(args.nm, elf), elf_sha256=provenance.sha256(elf))
    unknown = set(EXCLUSIONS) - {entry["test"] for entry in tests}
    if unknown:
        raise ValueError("exclusions absent from pinned suite: " + ", ".join(sorted(unknown)))
    report = {"schema_version": 2, "suite": "kv32-riscv-tests", "revision": revision,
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
        if (completed.returncode == 0 and report["schema_version"] == 1 and report["exit_status"] == 0
                and report["outcome"] == "pass" and report["tohost_value"] == 1
                and report["test_tohost"] == entry["tohost"]):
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


def run(args):
    manifest_path = args.manifest.resolve()
    manifest_hash = provenance.sha256(manifest_path)
    manifest = provenance.read_json(manifest_path)
    if (manifest["schema_version"] != 2 or manifest["suite"] != "kv32-riscv-tests"
            or manifest["revision"] != REVISION or manifest["env_revision"] != ENV_REVISION):
        raise ValueError("manifest does not match the pinned riscv-tests suite with ELF fingerprints")
    entries = [entry for entry in manifest["tests"] if args.filter in entry["test"]]
    names = [entry["test"] for entry in entries]
    if len(set(names)) != len(names) or any(not re.fullmatch(r"rv32(u[iac]|mi)-p-[a-z0-9_-]+", name) for name in names):
        raise ValueError("manifest contains duplicate or invalid riscv-tests names")
    if not any(entry["status"] == "built" for entry in entries):
        raise ValueError("no built tests match the filter; run make riscv-tests-elfs first")
    if any(entry["status"] not in ("built", "skip") for entry in entries):
        raise ValueError("manifest contains build failures; rebuild the suite")
    for entry in entries:
        registered = EXCLUSIONS.get(entry["test"])
        if (entry["status"] == "skip") != (registered is not None) or (registered and entry.get("reason") != registered):
            raise ValueError(f"unregistered riscv-tests exclusion: {entry['test']}")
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
    if args.command == "run" and (args.max_cycles <= 0 or args.timeout <= 0 or args.jobs <= 0
                                   or not 0 <= args.seed < 1 << 64
                                   or not 0 <= args.req_stall < 1 << 32 or not 0 <= args.rsp_stall < 1 << 32):
        parser.error("invalid cycle/timeout/jobs, seed or stall limits")
    try:
        return build(args) if args.command == "build" else run(args)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(2, f"riscv-tests: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
