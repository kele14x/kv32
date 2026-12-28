"""Tests for build layout, upstream ISA selection and simulator result handling."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run_riscv_tests as suite


class RiscvTestsRunnerTest(unittest.TestCase):
    def setUp(self):
        (suite.ROOT / "build").mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="unit-tests-", dir=suite.ROOT / "build")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.entry = {"test": "rv32ui-p-add", "group": "rv32ui", "elf": "/test/add.elf", "tohost": 0x80001000}
        self.report = {"schema_version": 1, "exit_status": 0, "outcome": "pass",
                       "tohost_value": 1, "test_tohost": self.entry["tohost"]}

    def invoke(self, report, returncode=0):
        def simulate(command, **kwargs):
            path = Path(command[command.index("--summary") + 1])
            path.write_text(report if isinstance(report, str) else json.dumps(report))
            return subprocess.CompletedProcess(command, returncode, "stdout", "stderr")
        with patch.object(suite.subprocess, "run", side_effect=simulate):
            return suite.run_one(Path("/sim"), self.entry, self.directory, 1000, 10, 7, 3, 5)

    def test_pass_requires_no_uart(self):
        result = self.invoke(self.report)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["command"][-6:], ["--seed", "7", "--req-stall", "3", "--rsp-stall", "5"])
        self.assertEqual((self.directory / "rv32ui-p-add.stdout.txt").read_text(), "stdout")

    def test_failures_are_not_accepted_as_pass(self):
        for field, value in (("exit_status", 1), ("outcome", "fail"), ("outcome", "timeout"),
                             ("tohost_value", 3), ("schema_version", 2), ("test_tohost", 0x80002000)):
            with self.subTest(field=field, value=value):
                result = self.invoke(dict(self.report, **{field: value}))
                self.assertEqual(result["status"], "fail")
        self.assertEqual(self.invoke(self.report, returncode=1)["status"], "fail")
        self.assertEqual(self.invoke(self.report, returncode=-9)["status"], "fail")

    def test_missing_and_invalid_summary(self):
        completed = subprocess.CompletedProcess([], -6, "", "assertion failed")
        with patch.object(suite.subprocess, "run", return_value=completed):
            result = suite.run_one(Path("/sim"), self.entry, self.directory, 1000, 10)
        self.assertEqual(result["status"], "fail")
        self.assertIn("no simulator summary", result["error"])
        self.assertEqual(self.invoke("invalid JSON")["status"], "fail")
        self.assertEqual(self.invoke({})["status"], "fail")

    def test_host_timeout(self):
        with patch.object(suite.subprocess, "run", side_effect=subprocess.TimeoutExpired("sim", 10)):
            result = suite.run_one(Path("/sim"), self.entry, self.directory, 1000, 10)
        self.assertEqual(result["status"], "fail")
        self.assertIn("host timeout", result["error"])

    def test_symbol_address_is_not_assumed_fixed(self):
        with patch.object(suite, "output", return_value="80003000 D tohost\n80000000 T _start"):
            self.assertEqual(suite.tohost_address(Path("nm"), Path("test.elf")), 0x80003000)
        for symbols in ("80000000 T _start", "80003001 D tohost", "80003000 D tohost\n80004000 D tohost"):
            with self.subTest(symbols=symbols), patch.object(suite, "output", return_value=symbols):
                with self.assertRaises(ValueError):
                    suite.tohost_address(Path("nm"), Path("test.elf"))

    def test_upstream_makefrag_selection(self):
        directory = self.directory / "isa" / "rv32ui"
        directory.mkdir(parents=True)
        fragment = directory / "Makefrag"
        fragment.write_text("rv32ui_sc_tests = \\\n  simple add \\\n  sub\nrv32ui_p_tests = other\n")
        self.assertEqual(suite.test_names(self.directory, "rv32ui"), ["simple", "add", "sub"])
        fragment.write_text("rv32ui_sc_tests = ../bad\n")
        with self.assertRaises(ValueError):
            suite.test_names(self.directory, "rv32ui")

    def test_wrong_dependency_revision_rejected(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory)
        with patch.object(suite, "output", side_effect=["wrong", suite.ENV_REVISION]):
            with self.assertRaisesRegex(ValueError, "expected riscv-tests"):
                suite.build(args)

    def test_dirty_sources_and_environment_rejected(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory)
        for statuses in ([" M isa/rv32ui/add.S"], ["", " M p/riscv_test.h"]):
            with self.subTest(statuses=statuses):
                with patch.object(suite, "output", side_effect=[suite.REVISION, suite.ENV_REVISION] + statuses):
                    with self.assertRaisesRegex(ValueError, "dirty upstream checkout"):
                        suite.build(args)

    def test_missing_linker_is_rejected_before_building(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory, gcc=Path("riscv32-unknown-elf-gcc"))
        with patch.object(suite, "output", side_effect=[suite.REVISION, suite.ENV_REVISION, "", "", "missing-ld"]), \
                patch.object(suite.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "cannot find linker missing-ld"):
                suite.build(args)

    def test_gcc_build_uses_gnu_tools(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory, build_dir=self.directory,
                                  gcc=Path("riscv64-unknown-elf-gcc"), nm=Path("riscv64-unknown-elf-nm"))
        names = {"rv32ui": ["simple", "fence_i", "ma_data"], "rv32ua": ["amoadd_w"],
                 "rv32uc": ["rvc"], "rv32mi": ["scall", "breakpoint", "zicntr", "pmpaddr"]}
        versions = [suite.REVISION, suite.ENV_REVISION, "", "", "/gnu/bin/ld", "gcc version", "GNU ld version"]
        with patch.object(suite, "output", side_effect=versions), \
                patch.object(suite.shutil, "which", return_value="/gnu/bin/ld"), \
                patch.object(suite, "test_names", side_effect=lambda source, group: names[group]), \
                patch.object(suite, "tohost_address", return_value=0x80001000), \
                patch.object(suite.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as compile_test:
            self.assertEqual(suite.build(args), 0)
        marches = {}
        for call in compile_test.call_args_list:
            command = call.args[0]
            group = Path(command[-3]).parent.name
            with self.subTest(group=group):
                self.assertEqual(command[0], "riscv64-unknown-elf-gcc")
                self.assertIn("-Wl,--no-relax", command)
                self.assertIn("-no-pie", command)
                self.assertFalse(any(flag.startswith(("--target=", "-fuse-ld=")) for flag in command))
                march, = [flag for flag in command if flag.startswith("-march=")]
                marches[group] = march
        self.assertEqual(marches, {"rv32ui": "-march=rv32ia_zicsr", "rv32ua": "-march=rv32ia_zicsr",
                                    "rv32uc": "-march=rv32iac_zicsr", "rv32mi": "-march=rv32ia_zicsr"})
        manifest = json.loads((self.directory / "riscv-tests" / "manifest.json").read_text())
        self.assertEqual(manifest["compiler_type"], "gcc")
        self.assertEqual(manifest["compiler"], "gcc version")
        self.assertEqual(manifest["linker"], "GNU ld version")
        compressed, = [test for test in manifest["tests"] if test["group"] == "rv32uc"]
        self.assertEqual((compressed["test"], compressed["status"]), ("rv32uc-p-rvc", "built"))

    def manifest(self, entries):
        manifest = self.directory / "manifest.json"
        manifest.write_text(json.dumps({"schema_version": 1, "suite": "kv32-riscv-tests",
                                        "revision": suite.REVISION, "env_revision": suite.ENV_REVISION,
                                        "tests": entries}))
        return argparse.Namespace(manifest=manifest, build_dir=self.directory, filter="", jobs=1,
                                  sim=Path("/sim"), max_cycles=1000, timeout=10, seed=1, req_stall=0, rsp_stall=0)

    def test_skips_are_reported_separately(self):
        skipped = {"test": "rv32ui-p-fence_i", "group": "rv32ui", "status": "skip", "reason": "unsupported"}
        args = self.manifest([dict(self.entry, status="built"), skipped])
        with patch.object(suite, "run_one", return_value=dict(self.entry, status="pass")):
            self.assertEqual(suite.run(args), 0)
        path, = self.directory.glob("riscv-tests-*/results.json")
        report = json.loads(path.read_text())
        self.assertEqual((report["passed"], report["failed"], report["skipped"]), (1, 0, 1))

    def test_simulation_failure_returns_nonzero(self):
        args = self.manifest([dict(self.entry, status="built")])
        with patch.object(suite, "run_one", return_value=dict(self.entry, status="fail", error="bad result")):
            self.assertEqual(suite.run(args), 1)

    def test_empty_filter_and_build_failures_rejected(self):
        args = self.manifest([dict(self.entry, status="built")])
        args.filter = "no-such-test"
        with self.assertRaisesRegex(ValueError, "no built tests"):
            suite.run(args)
        args = self.manifest([dict(self.entry, status="built"), {"test": "bad", "status": "build-fail"}])
        with self.assertRaisesRegex(ValueError, "build failures"):
            suite.run(args)

    def test_output_scripts_reject_paths_outside_build(self):
        scripts = [("tools/configure.py", []),
                   ("tests/run_tests.py", ["--sim", sys.executable]),
                   ("tests/run_arch_tests.py", ["--sim", sys.executable, "--elf-dir", str(self.directory)]),
                   ("tests/run_sail_diff.py", ["--sail", sys.executable, "--results", str(self.directory / "missing.json")]),
                   ("tests/run_riscv_tests.py", ["build"])]
        escape = self.directory / "escape"
        escape.symlink_to(suite.ROOT, target_is_directory=True)
        paths = [suite.ROOT, suite.ROOT / "rtl", suite.ROOT.parent / "kv32-invalid-build",
                 escape / "invalid-build"]
        for script, options in scripts:
            for path in paths:
                with self.subTest(script=script, path=path):
                    result = subprocess.run([sys.executable, str(suite.ROOT / script), *options,
                                             "--build-dir", str(path)], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("repository's build/ directory", result.stderr)
        self.assertFalse((suite.ROOT.parent / "kv32-invalid-build").exists())
        self.assertFalse((suite.ROOT / "invalid-build").exists())

    def test_configure_accepts_nested_build_and_viewer_output(self):
        output = self.directory / "nested"
        command = [sys.executable, str(suite.ROOT / "tools/configure.py")]
        subprocess.run(command + ["--build-dir", str(output), "--verilator", sys.executable,
                                  "--cxx", sys.executable], check=True, capture_output=True)
        self.assertTrue((output / "generated/kv32_config.h").is_file())
        subprocess.run(command + ["--viewer", "--viewer-dir", str(output / "viewer")],
                       check=True, capture_output=True)
        self.assertEqual((output / "viewer/kv32_config.svh").read_text(),
                         (output / "generated/kv32_config.svh").read_text())
        result = subprocess.run(command + ["--viewer", "--viewer-dir", str(suite.ROOT / "config")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)

    def test_riscv_cli_accepts_nested_build_directory(self):
        output = self.directory / "nested"
        with patch.object(sys, "argv", ["run_riscv_tests.py", "build", "--build-dir", str(output)]), \
                patch.object(suite, "build", return_value=0) as build:
            self.assertEqual(suite.main(), 0)
        self.assertEqual(build.call_args.args[0].build_dir, output.resolve())
        self.assertEqual(build.call_args.args[0].gcc, Path("riscv32-unknown-elf-gcc"))
        self.assertEqual(build.call_args.args[0].nm, Path("riscv32-unknown-elf-nm"))

    def test_riscv_cli_rejects_llvm_options(self):
        for option in ("--clang", "--lld"):
            with self.subTest(option=option):
                result = subprocess.run([sys.executable, str(suite.ROOT / "tests/run_riscv_tests.py"),
                                         "build", "--build-dir", str(self.directory), option, "tool"],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn("unrecognized arguments", result.stderr)

    def test_make_defaults_and_git_ignore(self):
        native = subprocess.run(["make", "-n", "configure"], cwd=suite.ROOT,
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(str(suite.ROOT / "build/native-"), native)
        docker = subprocess.run(["make", "-n", "docker-riscv-tests"], cwd=suite.ROOT,
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(str(suite.ROOT / "build/docker"), docker)
        self.assertIn("BUILD_DIR=/work/kv32/build/docker", docker)
        self.assertNotIn(str(suite.ROOT) + "-docker-build", docker)
        firmware = subprocess.run(["make", "-n", "-B", "-C", str(suite.ROOT / "firmware")],
                                  capture_output=True, text=True, check=True).stdout
        self.assertIn("riscv32-unknown-elf-gcc", firmware)
        self.assertIn("riscv32-unknown-elf-readelf", firmware)
        self.assertNotIn("--target=", firmware)
        self.assertNotIn("-fuse-ld=", firmware)
        for target in ("docker-test", "docker-firmware", "docker-fpga-prep"):
            with self.subTest(target=target):
                command = subprocess.run(["make", "-n", target], cwd=suite.ROOT,
                                         capture_output=True, text=True, check=True).stdout
                self.assertIn("--platform linux/amd64", command)
                self.assertIn("make " + target.removeprefix("docker-"), command)
                self.assertIn("CROSS_COMPILE=", command)
                self.assertNotIn("LLVM", command)
        result = subprocess.run(["git", "check-ignore", str(self.directory / "artifact")],
                                cwd=suite.ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        for name in ("BUILD_DIR", "ACT_BUILD_DIR", "ACT_WORKDIR", "SYN_OUT", "DOCKER_BUILD_DIR"):
            with self.subTest(variable=name):
                result = subprocess.run(["make", "-n", "help", f"{name}={suite.ROOT.parent / 'kv32-invalid-build'}"],
                                        cwd=suite.ROOT, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Build outputs must be under", result.stderr)
        result = subprocess.run(["make", "-n", "-C", str(suite.ROOT / "firmware"),
                                 f"OUT={suite.ROOT.parent / 'kv32-invalid-build'}"],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OUT must be under", result.stderr)


if __name__ == "__main__":
    unittest.main()
