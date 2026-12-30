"""Tests for build layout, upstream ISA selection and simulator result handling."""
import argparse
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run_riscv_tests as suite
import run_arch_tests as act
import kv32_provenance as provenance


class RiscvTestsRunnerTest(unittest.TestCase):
    def setUp(self):
        build = Path(os.environ.get("KV32_UNIT_BUILD_DIR", suite.ROOT / "build"))
        build.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="unit-tests-", dir=build)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        elf = self.directory / "add.elf"
        elf.write_bytes(b"sample ELF")
        self.entry = {"test": "rv32ui-p-add", "group": "rv32ui", "elf": str(elf), "tohost": 0x80001000,
                      "elf_sha256": suite.provenance.sha256(elf)}
        config = {"clock_hz": 10000000, "uart_div": 87, "test_tohost": self.entry["tohost"]}
        sim = Path(sys.executable).resolve()
        self.identity = suite.provenance.Build(sim, 2, {"build_id": "test-build", "inputs": {"config": config},
                                                        "sim_sha256": suite.provenance.sha256(sim)})
        self.report = {"schema_version": 1, "exit_status": 0, "outcome": "pass", "pipeline_version": 2,
                       "tohost_value": 1, **config}

    def invoke(self, report, returncode=0):
        directory = Path(tempfile.mkdtemp(dir=self.directory))

        def simulate(command, **kwargs):
            params, path = suite.provenance._parameters(command, self.identity.manifest["inputs"]["config"])
            fields = dict(params, build_id="test-build", run_id=kwargs["env"][suite.provenance.RUN_ID_ENV])
            path.write_text(report if isinstance(report, str) else json.dumps(fields | report))
            return subprocess.CompletedProcess(command, returncode, "stdout", "stderr")
        with patch.object(suite.subprocess, "run", side_effect=simulate):
            return suite.run_one(self.identity, self.entry, directory, 1000, 10, 7, 3, 5)

    def test_pass_requires_no_uart(self):
        result = self.invoke(self.report)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["command"][-6:], ["--seed", "7", "--req-stall", "3", "--rsp-stall", "5"])
        self.assertEqual((Path(result["invocation"]["summary"]["path"]).parent / "rv32ui-p-add.stdout.txt").read_text(), "stdout")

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
            result = suite.run_one(self.identity, self.entry, self.directory, 1000, 10)
        self.assertEqual(result["status"], "fail")
        self.assertIn("no simulator summary", result["error"])
        self.assertEqual(self.invoke("invalid JSON")["status"], "fail")
        self.assertEqual(self.invoke({})["status"], "fail")

    def test_host_timeout(self):
        with patch.object(suite.subprocess, "run", side_effect=subprocess.TimeoutExpired("sim", 10)):
            result = suite.run_one(self.identity, self.entry, self.directory, 1000, 10)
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
        with patch.object(suite.provenance, "checkout_revision", side_effect=["wrong", suite.ENV_REVISION]):
            with self.assertRaisesRegex(ValueError, "expected riscv-tests"):
                suite.build(args)

    def test_dirty_sources_and_environment_rejected(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory)
        for statuses in ([" M isa/rv32ui/add.S"], ["", " M p/riscv_test.h"]):
            with self.subTest(statuses=statuses):
                with patch.object(suite.provenance, "checkout_revision", side_effect=[suite.REVISION, suite.ENV_REVISION]), \
                        patch.object(suite, "output", side_effect=statuses):
                    with self.assertRaisesRegex(ValueError, "dirty upstream checkout"):
                        suite.build(args)

    def test_missing_linker_is_rejected_before_building(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory, gcc=Path("riscv32-unknown-elf-gcc"))
        with patch.object(suite.provenance, "checkout_revision", side_effect=[suite.REVISION, suite.ENV_REVISION]), \
                patch.object(suite, "output", side_effect=["", "", "missing-ld"]), \
                patch.object(suite.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "cannot find linker missing-ld"):
                suite.build(args)

    def test_gcc_build_uses_gnu_tools(self):
        args = argparse.Namespace(riscv_tests_dir=self.directory, build_dir=self.directory,
                                  gcc=Path("riscv64-unknown-elf-gcc"), nm=Path("riscv64-unknown-elf-nm"))
        names = {"rv32ui": ["simple", "fence_i", "ma_data"], "rv32ua": ["amoadd_w"],
                 "rv32uc": ["rvc"], "rv32mi": ["scall", "breakpoint", "zicntr", "pmpaddr"]}
        versions = ["", "", "/gnu/bin/ld", "gcc version", "GNU ld version"]

        def compile_elf(command, **kwargs):
            Path(command[-1]).write_bytes(b"compiled fixture")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(suite.provenance, "checkout_revision", side_effect=[suite.REVISION, suite.ENV_REVISION]), \
                patch.object(suite, "output", side_effect=versions), \
                patch.object(suite.shutil, "which", return_value="/gnu/bin/ld"), \
                patch.object(suite, "test_names", side_effect=lambda source, group: names[group]), \
                patch.object(suite, "tohost_address", return_value=0x80001000), \
                patch.object(suite.subprocess, "run", side_effect=compile_elf) as compile_test:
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
        manifest.write_text(json.dumps({"schema_version": 2, "suite": "kv32-riscv-tests",
                                        "revision": suite.REVISION, "env_revision": suite.ENV_REVISION,
                                        "tests": entries}))
        return argparse.Namespace(manifest=manifest, build_dir=self.directory, filter="", jobs=1,
                                  sim=self.identity.sim, pipeline_version=2, max_cycles=1000, timeout=10, seed=1,
                                  req_stall=0, rsp_stall=0)

    def test_skips_are_reported_separately(self):
        skipped = {"test": "rv32ui-p-fence_i", "group": "rv32ui", "status": "skip",
                   "reason": suite.EXCLUSIONS["rv32ui-p-fence_i"]}
        args = self.manifest([dict(self.entry, status="built"), skipped])
        with patch.object(suite.provenance, "load_build", return_value=self.identity), \
                patch.object(suite, "run_one", return_value=dict(self.entry, status="pass")):
            self.assertEqual(suite.run(args), 0)
        path, = self.directory.glob("riscv-tests-*/results.json")
        report = json.loads(path.read_text())
        self.assertEqual((report["passed"], report["failed"], report["skipped"]), (1, 0, 1))

    def test_simulation_failure_returns_nonzero(self):
        args = self.manifest([dict(self.entry, status="built")])
        with patch.object(suite.provenance, "load_build", return_value=self.identity), \
                patch.object(suite, "run_one", return_value=dict(self.entry, status="fail", error="bad result")):
            self.assertEqual(suite.run(args), 1)

    def test_empty_filter_and_build_failures_rejected(self):
        args = self.manifest([dict(self.entry, status="built")])
        args.filter = "no-such-test"
        with self.assertRaisesRegex(ValueError, "no built tests"):
            suite.run(args)
        args = self.manifest([dict(self.entry, status="built"), {"test": "rv32ui-p-sub", "status": "build-fail"}])
        with self.assertRaisesRegex(ValueError, "build failures"):
            suite.run(args)

    def test_output_scripts_reject_paths_outside_build(self):
        scripts = [("tools/configure.py", []),
                   ("tests/run_tests.py", ["--sim", sys.executable]),
                   ("tests/run_arch_tests.py", ["--sim", sys.executable, "--elf-dir", str(self.directory),
                                                "--act-dir", str(self.directory)]),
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
        env = {key: value for key, value in os.environ.items()
               if key not in {"MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL", "BUILD_DIR", "DOCKER_BUILD_DIR",
                              "PLATFORM_CONFIG", "CROSS_COMPILE", "FIRMWARE_OUT", "FPGA_OUT", "FIRMWARE_ELF"}}
        native = subprocess.run(["make", "-n", "configure"], cwd=suite.ROOT, env=env,
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(str(suite.ROOT / "build/native-"), native)
        docker = subprocess.run(["make", "-n", "docker-riscv-tests"], cwd=suite.ROOT, env=env,
                                capture_output=True, text=True, check=True).stdout
        self.assertIn(str(suite.ROOT / "build/docker"), docker)
        self.assertIn("BUILD_DIR=/work/kv32/build/docker", docker)
        self.assertNotIn(str(suite.ROOT) + "-docker-build", docker)
        firmware = subprocess.run(["make", "-n", "-B", "-C", str(suite.ROOT / "firmware")],
                                  capture_output=True, text=True, check=True, env=env).stdout
        self.assertIn("riscv32-unknown-elf-gcc", firmware)
        self.assertIn("riscv32-unknown-elf-readelf", firmware)
        self.assertNotIn("--target=", firmware)
        self.assertNotIn("-fuse-ld=", firmware)
        for target in ("docker-test", "docker-firmware", "docker-fpga-prep"):
            with self.subTest(target=target):
                command = subprocess.run(["make", "-n", target], cwd=suite.ROOT, env=env,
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


class IdentityAndActTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.elf = self.root / "Sm_mcause-00.elf"
        self.elf.write_bytes(b"standalone ELF identity fixture")
        self.summary = self.root / "summary.json"
        self.sim = Path(sys.executable).resolve()
        self.config = {"test_tohost": 0x80001000, "clock_hz": 10000000, "uart_div": 2}
        self.manifest = {"build_id": "test-build", "inputs": {"config": self.config},
                         "sim_sha256": provenance.sha256(self.sim)}
        self.build = provenance.Build(self.sim, 2, self.manifest)
        self.command = [self.sim, "--elf", self.elf, "--summary", self.summary,
                        "--seed", "7", "--req-stall", "3", "--rsp-stall", "5"]

    def test_runtime_identity_checks_each_parameter(self):
        first = provenance.Invocation(self.command, self.build)
        valid = dict(first.params, schema_version=1, pipeline_version=2, exit_status=0,
                     build_id=self.manifest["build_id"], run_id=first.run_id, **{
                         k: self.config[k] for k in ("clock_hz", "uart_div")})
        self.summary.write_text(json.dumps(valid))
        self.assertEqual(first.validate(0), valid)
        with self.assertRaisesRegex(ValueError, "stale invocation output"):
            provenance.Invocation(self.command, self.build)
        self.summary.unlink()
        second = provenance.Invocation(self.command, self.build)
        self.summary.write_text(json.dumps(valid))
        with self.assertRaisesRegex(ValueError, "summary run_id mismatch"):
            second.validate(0)
        fresh = dict(valid, run_id=second.run_id)
        for key, value in (("pipeline_version", None), ("pipeline_version", 1), ("build_id", "old"),
                           ("elf", "other.elf"), ("seed", 1), ("req_stall", 0), ("rsp_stall", 0),
                           ("clock_hz", 1), ("max_cycles", 1), ("test_tohost", 0x80002000)):
            with self.subTest(key=key, value=value):
                changed = dict(fresh)
                if value is None:
                    changed.pop(key)
                else:
                    changed[key] = value
                self.summary.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, f"summary {key} mismatch"):
                    second.validate(0)
        self.summary.write_text(json.dumps(fresh))
        self.assertEqual(second.validate(0), fresh)
        self.elf.write_bytes(b"same name but replaced ELF")
        with self.assertRaisesRegex(ValueError, "ELF content changed"):
            second.validate(0)

    def test_reports_are_explicit_and_sealed(self):
        path = self.root / "results.json"
        provenance.write_json(path, {"suite": "kv32-rv32ia", "pipeline_version": 2})
        with self.assertRaisesRegex(ValueError, "lack M2 build/runtime provenance"):
            provenance.load_regression_results(path)
        path.unlink()
        provenance.write_json(path, {"suite": "kv32-rv32ia", "pipeline_version": 2, "provenance_schema": 1,
                                     "run_directory": str(self.root), "build": self.manifest})
        provenance.seal_regression_results(path)
        (self.root / "copied").mkdir()
        copied = self.root / "copied/results.json"
        copied.write_bytes(path.read_bytes())
        with self.assertRaisesRegex(ValueError, "unique run directory"):
            provenance.load_regression_results(copied)
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "report hash mismatch"):
            provenance.load_regression_results(path)

    def test_m2_rejects_legacy_binary_and_act_git_root(self):
        with self.assertRaisesRegex(ValueError, "M2 build manifest missing"):
            provenance.load_build(self.sim, 2)
        self.assertEqual(provenance.load_build(self.sim, 1).pipeline_version, 1)
        with self.assertRaisesRegex(ValueError, "not checkout"):
            act.act_identity(act.ACT_CONFIG)

    def test_act_mock_process_and_terminal_contract(self):
        digest = provenance.sha256(self.elf)
        success = f'\nRVCP-SUMMARY: TEST PASSED - Test File "{self.elf.stem}.S"\n\n'

        def run(console, process_status=0, tohost=1, summary_status=0):
            directory = Path(tempfile.mkdtemp(dir=self.root))

            def simulate(command, **kwargs):
                params, report_path = provenance._parameters(command, self.config)
                params.update(clock_hz=self.config["clock_hz"], uart_div=self.config["uart_div"],
                              schema_version=1, pipeline_version=2, build_id=self.manifest["build_id"],
                              run_id=kwargs["env"][provenance.RUN_ID_ENV], exit_status=summary_status,
                              cycles=20, retirements=2, outcome="pass", tohost_value=tohost,
                              uart_decoded_bytes=list(console.encode()), uart_tx_bytes=list(console.encode()),
                              uart_frame_errors=0, uart_aborted_frames=0, uart_pending=False)
                provenance.write_json(report_path, params)
                return subprocess.CompletedProcess(command, process_status, "", "")

            with patch.object(act.subprocess, "run", side_effect=simulate):
                return act.run_one(self.build, self.elf, directory, 1000, 10, elf_sha256=digest)

        self.assertEqual(run(success)["status"], "pass")
        for result, reason in ((run(success, process_status=2), "exit_status mismatch"),
                               (run(success, process_status=2, summary_status=2), "process exit 2"),
                               (run(success, tohost=3), "tohost=1"),
                               (run(success + "RVCP-SUMMARY: TEST FAILED"), "UART success record"),
                               (run("no mark"), "UART success record")):
            self.assertEqual(result["status"], "fail")
            self.assertIn(reason, result["error"])

    def test_act_one_structured_exact_xfail(self):
        deviation, = provenance.read_json(act.DEVIATIONS_PATH)["deviations"]
        failure = ('RVCP-SUMMARY: TEST FAILED - Test File "Sm_mcause-00.S"\n\n'
                   'RVCP: DEBUG INFORMATION FOLLOWS\n'
                   'RVCP: Test Info: "test: 9; cg: Sm_mcause_cg; cp: cp_mcause_write_exception; bin: b_8"\n'
                   'RVCP: Instruction: 0x34231073\n'
                   'RVCP: Approximate address (failure may be slightly after this): 0x80001104\n'
                   'RVCP: Register: x6\nRVCP: Bad Value:      0x00000000\nRVCP: Expected Value: 0x00000008\n'
                   'RVCP: END OF DEBUG INFORMATION')

        header = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01", 2, 243, 1, 0x80000000,
                             52, 0, 0, 52, 32, 1, 0, 0, 0)
        program = struct.pack("<8I", 1, 84, 0x80000000, 0x80000000, 4, 4, 5, 4)
        image = header + program + b"\x13\0\0\0"
        self.elf.write_bytes(image)
        deviation["elf_sha256"] = provenance.sha256(self.elf)

        def result(console, tohost=3):
            report = dict(outcome="fail", tohost_value=tohost, cycles=100, retirements=13,
                          uart_decoded_bytes=list(console.encode()), uart_tx_bytes=list(console.encode()),
                          uart_frame_errors=0, uart_aborted_frames=0, uart_pending=False)
            return act.classify(self.elf, 1, report, deviation)

        self.assertEqual(result(failure)["status"], "known-deviation")
        for changed in (image + b"different non-loaded debug metadata", image[:-1] + b"\x01"):
            self.elf.write_bytes(changed)
            with self.assertRaisesRegex(ValueError, "ELF SHA-256 mismatch"):
                result(failure)
        self.elf.write_bytes(image)
        with self.assertRaisesRegex(ValueError, "terminal exit/tohost mismatch"):
            result(failure, tohost=5)
        for console in (failure.replace("; bin:", "\n; bin:"), failure + "\n" + failure.replace("b_8", "b_9")):
            with self.assertRaisesRegex(ValueError, "exactly one matching structured failure record"):
                result(console)


if __name__ == "__main__":
    unittest.main()
