"""Generate matching RTL/C++ constants and record the tools actually used."""
import argparse
import json
from pathlib import Path
import platform
import shlex
import subprocess
import sys

import kv32_platform_config as platform_config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import kv32_provenance as provenance


def relative_name(path):
    path = Path(path).resolve()
    return str(path.relative_to(ROOT) if ROOT in path.parents else path)


def sim_build(args, build):
    import fcntl
    import os

    argv = args.compile
    split = argv.index("--check")
    compile_cmd, check_cmd = argv[:split], argv[split + 1:]
    if not compile_cmd or not check_cmd:
        raise ValueError("--compile needs build and --check commands")
    generated_dir = build / "generated"
    sim = build / "obj" / "kv32_sim"
    sidecar = provenance.build_sidecar(sim)
    sim.parent.mkdir(parents=True, exist_ok=True)
    config = args.config.resolve()
    sources = {relative_name(p): p for name in compile_cmd[1:]
               for p in [Path(name).resolve()] if p.suffix in (".sv", ".cpp") and p.is_file()}
    if "sim/main.cpp" not in sources or "sim/kv32_sim_top.sv" not in sources:
        raise ValueError("cannot identify the simulator compile inputs")
    # Include project-owned headers as inputs, independently of the Verilator argument list.
    for folder in (ROOT / "rtl", ROOT / "sim"):
        for suffix in ("*.vh", "*.svh", "*.h", "*.hpp"):
            sources.update((relative_name(p), p) for p in folder.rglob(suffix))

    def hashes(paths):
        return {name: provenance.sha256(path) for name, path in paths.items()}

    def compile_inputs():
        return {"sources": hashes(sources), "config_sha256": provenance.sha256(config),
                "generated": hashes({name: generated_dir / name for name in provenance.GENERATED})}

    def workspace():
        paths = provenance.git(ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        files = {}
        for name in sorted(set(os.fsdecode(p) for p in paths.split(b"\0") if p)):
            path = ROOT / name
            if path.is_file():
                files[name] = path
        return hashes(files)

    with (build / ".sim-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sidecar.exists():
            sidecar.unlink()
        head = provenance.checkout_revision(ROOT)
        actual_inputs = compile_inputs()
        tree = workspace()
        tools = provenance.read_json(build / "tool_versions.json")
        tools = dict(tools, verilator_root=subprocess.check_output(
            [args.verilator, "--getenv", "VERILATOR_ROOT"], text=True).strip())
        dependencies = provenance.git(ROOT, "submodule", "status", "--recursive").decode().splitlines()
        trace_parameters = [flag for flag in compile_cmd if flag.startswith("-GCHECK_TRACE_OFF=")]
        inputs = dict(actual_inputs, head=head, worktree=tree, worktree_sha256=provenance.digest_json(tree),
                      config_source=relative_name(config), config=provenance.read_json(generated_dir / "platform.json"),
                      tools=tools, dependencies=dependencies, compile_command=compile_cmd, check_command=check_cmd,
                      build_environment={name: os.environ[name] for name in ("AR", "CC", "CFLAGS", "CPPFLAGS",
                          "CXXFLAGS", "LDFLAGS", "MAKEFLAGS", "OBJCACHE", "SYSTEMC_HOME", "VERILATOR_ROOT")
                                         if name in os.environ},
                      trace={"primary": "on", "CHECK_TRACE_OFF": trace_parameters[-1].split("=", 1)[1]
                             if trace_parameters else "1'b0"})
        build_id = provenance.digest_json(inputs)
        header = generated_dir / "kv32_build_id.h"
        text = f'#pragma once\n#include <cstdlib>\n#define KV32_BUILD_ID "{build_id}"\n'
        if not header.exists() or header.read_text() != text:
            header.write_text(text)
        subprocess.run(compile_cmd, check=True)
        subprocess.run(check_cmd, check=True)
        if compile_inputs() != actual_inputs or provenance.checkout_revision(ROOT) != head or header.read_text() != text:
            raise ValueError("compiled inputs changed during the build; rerun make build")
        temp_sidecar = sidecar.with_name(sidecar.name + "." + build_id)
        if temp_sidecar.exists():
            temp_sidecar.unlink()
        provenance.write_json(temp_sidecar, {"schema_version": provenance.BUILD_SCHEMA, "pipeline_version": 2,
                                              "build_id": build_id, "sim_sha256": provenance.sha256(sim), "inputs": inputs})
        temp_sidecar.replace(sidecar)


def version(command):
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=True)
    except FileNotFoundError:
        raise RuntimeError(f"tool not found: {command[0]}") from None
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{' '.join(command)} failed with status {error.returncode}") from None
    return (result.stdout or result.stderr).splitlines()[0]


def generated(path, text):
    if path.exists():
        if path.read_text() != text:
            raise RuntimeError(f"configuration changed since {path} was generated; "
                               "choose a fresh BUILD_DIR rather than overwrite it")
    else:
        with path.open("x") as output:
            output.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build-dir", type=Path)
    mode.add_argument("--viewer", action="store_true",
                      help="refresh build/viewer/kv32_config.svh for the RTL viewer without build tools")
    parser.add_argument("--viewer-dir", type=Path, default=ROOT / "build" / "viewer",
                        help="header output directory for --viewer")
    parser.add_argument("--config", type=Path, default=platform_config.DEFAULT_PATH,
                        help="platform JSON (default: config/platform.json)")
    parser.add_argument("--verilator", default="verilator")
    parser.add_argument("--cxx", default="clang++")
    parser.add_argument("--vflags", default="", help="Verilator flags used by the build, recorded verbatim")
    parser.add_argument("--compile", nargs=argparse.REMAINDER, help="simulator compile command followed by --check and the syntax-check command")
    args = parser.parse_args()
    if args.viewer and args.compile is not None:
        parser.error("--compile requires --build-dir")
    build = (args.build_dir if args.build_dir is not None else args.viewer_dir).resolve()
    if build != ROOT / "build" and ROOT / "build" not in build.parents:
        parser.error("output directory must be under the repository's build/ directory")
    try:
        # The viewer header only needs RTL-level rules; every build is a test harness.
        values = platform_config.load_validated(args.config, harness=not args.viewer)
    except platform_config.ConfigError as error:
        parser.error(f"{args.config}: {error}")
    keys = platform_config.KEYS
    sv = "// Generated from config/platform.json; do not edit.\n"
    for key in keys[:4] + keys[6:]:
        sv += f"localparam logic [31:0] {key.upper()} = 32'h{values[key]:08x};\n"
    if args.viewer:
        build.mkdir(parents=True, exist_ok=True)
        header = build / "kv32_config.svh"
        if not header.exists() or header.read_text() != sv:
            header.write_text(sv)
        print(f"Configured RTL viewer header: {header}")
        return 0
    try:
        out = build / "generated"
        out.mkdir(parents=True, exist_ok=True)
        cpp = "// Generated from config/platform.json; do not edit.\n#pragma once\n#include <cstdint>\nnamespace kv32 {\n"
        for key in keys:
            cpp += f"inline constexpr uint32_t {key.upper()} = 0x{values[key]:08x}u;\n"
        cpp += "}\n"
        generated(out / "kv32_config.svh", sv)
        generated(out / "kv32_config.h", cpp)
        # Regression input: the exact validated values compiled into this build.
        generated(out / "platform.json", json.dumps(values, indent=2) + "\n")
        vflags = shlex.split(args.vflags)
        tools = {
            "schema_version": 1,
            "config_source": str(args.config.resolve()),
            "verilator": version([args.verilator, "--version"]),
            "cxx": version([args.cxx, "--version"]),
            "python": platform.python_version(),
            "make": version(["make", "--version"]),
            "verilator_flags": vflags,
            "assertions_enabled": "--assert" in vflags,
            "fixture_generator": "tests/run_tests.py, fixture_version=5; no cross-compiler",
            "isa_spec_release": "20250508",
            "isa_spec_commit": "584390d9d872835b1bc45ab9ea946b56db3ad485",
        }
        generated(build / "tool_versions.json", json.dumps(tools, indent=2, sort_keys=True) + "\n")
        if args.compile is not None:
            sim_build(args, build)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"configure.py: error: {error}", file=sys.stderr)
        return 2
    print(f"Configured RTL and simulator from {args.config.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
