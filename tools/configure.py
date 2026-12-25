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
    args = parser.parse_args()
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
            "sail": "not integrated or pinned yet",
            "riscv_arch_test_act4": "not integrated or pinned yet",
        }
        generated(build / "tool_versions.json", json.dumps(tools, indent=2, sort_keys=True) + "\n")
    except (OSError, RuntimeError) as error:
        print(f"configure.py: error: {error}", file=sys.stderr)
        return 2
    print(f"Configured RTL and simulator from {args.config.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
