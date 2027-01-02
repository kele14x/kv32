#!/usr/bin/env python3
"""Run Gate G in a fresh directory, or regenerate its broad M1 fixture manifest."""

import argparse
from collections import Counter
import datetime
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import kv32_provenance as provenance
import run_tests as regression
from run_m1_m2_diff import EXCLUDED_OPTIONS, EXCLUSIONS, SAFE_OPTIONS, load_json

ROOT = Path(__file__).resolve().parents[1]
M1 = provenance.M1_REVISION
DEFAULT_CONFIG = ROOT / "config/platform.json"
M2_CALIBRATED_M1_SKIPS = {
    "csr_mcycle_low_write_at_carry": (
        "fixture embeds M2-calibrated mcycle carry delta in guest self-check; "
        "M1 cycle timing intentionally fails tohost"
    ),
}
TRACKS = ("unit", "lint", "regression", "m1-m2", "sail", "upstream-zero", "upstream-stalled", "act4")
COUNTS = ("pass", "partial", "skip", "xfail", "fail", "blocked")
ERRORS = (OSError, ValueError, KeyError, TypeError, AssertionError, subprocess.SubprocessError)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fresh_root(path):
    path = path.absolute()
    require(path.resolve() == path and path.parent == ROOT / "build" and
            path.name.startswith("gate-g-") and path.name != "gate-g-",
            "BUILD_DIR must be a fresh direct child of build/ named gate-g-*")
    path.parent.mkdir(exist_ok=True)
    path.mkdir(exist_ok=True)
    require(not any(path.iterdir()), f"refusing to reuse nonempty run directory: {path}")
    return path


def inside(path, parent):
    path = Path(path)
    require(path.is_absolute() and path.resolve() == path and parent in path.parents,
            f"artifact outside expected fresh directory {parent}: {path}")
    return path


def artifact(path):
    return {"path": str(path), "sha256": provenance.sha256(path)}


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class FixtureReplay(regression.Runner):
    """Reconstruct actual fixture definitions using validated timing for calibration.

    Runs the regression generators and their oracle, not a simulator. Recorded
    timing locates a calibrated input; guest data and the terminal word come
    from the regenerated fixture and its Python reference model.
    """

    def __init__(self, report):
        self.cfg = regression.Config(**report["config"])
        self.sim = Path(report["sim"])
        self.run_dir = Path(report["run_directory"])
        self.pipeline_version = 2
        self.firmware_elf = Path(report["firmware_input"]["path"])
        seeds = tuple(report["extended_random_seeds"])
        require(seeds[:len(regression.ROBUST_DEFAULT_RANDOM_SEEDS)] == regression.ROBUST_DEFAULT_RANDOM_SEEDS,
                "regression seed inventory differs from the current fixture generator")
        self.random_seeds = seeds[len(regression.ROBUST_DEFAULT_RANDOM_SEEDS):]
        self.original = {row["name"]: row for row in report["cases"]}
        self.results, self.traces, self.timings, self.summaries = [], {}, {}, {}
        self.seen, self.decisions, self.cases = set(), {}, []
        require(artifact(self.firmware_elf) == report["firmware_input"], "regression firmware identity changed")

    def take(self, name):
        require(name in self.original and name not in self.seen, f"invalid or duplicate regenerated fixture {name}")
        self.seen.add(name)
        return self.original[name]

    def invoke(self, name, elf_bytes, options):
        row = self.take(name)
        invocation = row["invocation"]
        directory = self.run_dir / name
        expected_command = [str(self.sim), "--elf", str(directory / "program.elf"),
                            "--trace", str(directory / "trace.jsonl"), "--summary", str(directory / "summary.json"),
                            *options]
        require(row["command"] == expected_command and (directory / "program.elf").read_bytes() == elf_bytes,
                f"{name}: regression ELF or command does not match regenerated fixture")
        report = row["summary"]
        events, timings = regression.read_trace(Path(invocation["trace"]["path"]), report["cycles"],
                                                report["reset_cycles"], self.pipeline_version)
        self.traces[name], self.timings[name], self.summaries[name] = events, timings, report
        replayed = {"name": name, "status": "fail", "returncode": row["returncode"]}
        self.results.append(replayed)
        return replayed, report, events

    def selection(self, name, expected, basis):
        require(self.results[-1]["name"] == name and self.results[-1]["status"] == "pass",
                f"{name}: regenerated oracle did not pass: {self.results[-1].get('error')}")
        row = self.original[name]
        path = row["invocation"]["elf"]["path"]
        require(type(expected) is int and 0 < expected < 1 << 32, f"{name}: oracle did not reach a tohost word")
        options = row["command"][7:]
        require(len(options) % 2 == 0, f"{name}: invalid execution options")
        flags = set(options[::2])
        allowed = SAFE_OPTIONS | set().union(*EXCLUDED_OPTIONS.values())
        require(not flags - allowed, f"{name}: unknown replay options {sorted(flags - allowed)}")
        skips = {k: EXCLUSIONS[k] for k, fields in EXCLUDED_OPTIONS.items() if fields & flags}
        manifest_skip = M2_CALIBRATED_M1_SKIPS.get(name)
        item = {"name": name, "elf": path, "args": options, "expect_tohost": expected}
        if manifest_skip:
            skips["manifest"] = manifest_skip
            item["skip_reason"] = manifest_skip
        self.cases.append(item)
        self.decisions[name] = {"selection": "declared-skip" if skips else "compare",
                                "reason": skips or "completed fixture; dynamic samples are classified by the comparator",
                                "expect_tohost": expected, "expectation_source": basis,
                                "guest_outcome": "pass" if expected == 1 else "expected-failure",
                                "elf": row["invocation"]["elf"], "args": options}

    def with_oracle(self, name, image):
        require(self.results[-1]["name"] == name and self.results[-1]["status"] == "pass",
                f"{name}: fixture replay failed: {self.results[-1].get('error')}")
        row = self.original[name]
        p = row["invocation"]["parameters"]
        reset = (regression.reset_cut(row["summary"], self.timings[name])
                 if p["reset_after_request"] is not None or p["reset_at_cycle"] is not None else None)
        oracle = regression.reference(self.cfg, image, p["fault"], p["fault_addr"],
                                      timings=self.timings[name], irq_start=p["irq_start"], irq_end=p["irq_end"],
                                      reset_at=reset, initial_epoch_start=p["reset_cycles"], pipeline_version=2)
        self.selection(name, oracle.counts["tohost_value"], "regression.reference on the regenerated fixture")

    def case(self, name, image, *args, **kwargs):
        super().case(name, image, *args, **kwargs)
        self.with_oracle(name, image)

    def robust_case(self, name, image, *args, **kwargs):
        super().robust_case(name, image, *args, **kwargs)
        self.with_oracle(name, image)

    def firmware_case(self, name, elf_path, *args, **kwargs):
        super().firmware_case(name, elf_path, *args, **kwargs)
        self.selection(name, 1, "firmware self-checking success convention in regression.Runner.firmware_case")

    def invalid_cli(self, image):
        elf, protected = self.run_dir / "cli-valid.elf", self.run_dir / "protected-output.txt"
        require(elf.read_bytes() == image.elf, "CLI control ELF differs from fixture")
        for name, options in regression.invalid_cli_cases(elf, protected).items():
            row = self.take("cli_" + name)
            command = [str(self.sim)] + ([] if name == "missing_elf" else ["--elf", str(elf)]) + options
            require(row["command"] == command and row["returncode"] == 2, f"CLI control mismatch: {name}")
            self.decisions[row["name"]] = {"selection": "not-selected", "reason": "CLI rejection control"}

    def finish(self):
        checked = {row["name"]: row for row in self.results}
        for name, row in self.original.items():
            if name in self.decisions:
                continue
            if name not in self.seen and name.startswith("required_") and "directory" not in row:
                reason = "regression coverage or inventory assertion, not a simulator invocation"
            elif name in checked and checked[name]["status"] == "pass":
                if row["returncode"] == 2 and row["summary"]["outcome"] == "error":
                    reason = "malformed ELF rejection control"
                elif name == "watchdog" and row["returncode"] == 3:
                    reason = "intentional watchdog timeout negative control"
                elif name.startswith("calibration_") and name.endswith("_prefix") and row["returncode"] == 3:
                    reason = "intentional physical request calibration prefix without guest termination"
                else:
                    raise ValueError(f"unclassified regenerated invocation: {name}")
            else:
                raise ValueError(f"missing or failed regenerated fixture: {name}")
            decision = self.decisions[name] = {"selection": "not-selected", "reason": reason}
            if "invocation" in row:
                decision.update(elf=row["invocation"]["elf"], args=row["command"][7:])


def generate_manifest(results, build, out):
    report = provenance.load_regression_results(results, build_dir=build)
    fixtures = FixtureReplay(report)
    regression.run_suite(fixtures, fixtures.cfg)
    fixtures.finish()
    require(any(d["selection"] == "compare" for d in fixtures.decisions.values()), "no deterministic replay candidates")
    out.mkdir()
    manifest = out / "manifest.json"
    provenance.write_json(manifest, {"cases": fixtures.cases})
    provenance.write_json(out / "source.json", {
        "schema_version": 1, "regression": artifact(results), "manifest": artifact(manifest),
        "fixture_generator": artifact(Path(regression.__file__).resolve()), "simulator": report["build"],
        "config": report["config"], "extended_random_seeds": report["extended_random_seeds"],
        "counts": dict(Counter(item["selection"] for item in fixtures.decisions.values())),
        "selection": fixtures.decisions,
    })
    print(json.dumps({"manifest": str(manifest), "source": str(out / "source.json")}))
    return manifest


def reported_path(log, parent, key="results"):
    """Consume this invocation's exact result marker; never scan output directories."""
    found = []
    with log.open(errors="replace") as stream:
        for line in stream:
            if key == "results" and line.startswith("Results: ") and line.rstrip().endswith(".json"):
                found.append(line.removeprefix("Results: ").strip())
            elif line.startswith("{"):
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and isinstance(value.get(key), str):
                    found.append(value[key])
    require(len(found) == 1, f"expected exactly one {key} path in {log}; got {found}")
    path = inside(found[0], parent)
    require(path.is_file(), f"{key} path printed but not written: {path}")
    return path


def inventory(rows, name_key, *, expected=None, aliases=None):
    require(isinstance(rows, list) and rows, "empty case inventory")
    counts = dict.fromkeys(COUNTS, 0)
    names = set()
    for row in rows:
        name, status = row[name_key], row["status"]
        if aliases:
            status = aliases.get(status, status)
        require(isinstance(name, str) and name and name not in names, f"invalid or duplicate reported case: {name}")
        require(status in counts, f"unknown result classification for {name}: {status}")
        names.add(name)
        counts[status] += 1
    if expected is not None:
        require(names == set(expected), f"case inventory differs: missing={sorted(set(expected)-names)}, extra={sorted(names-set(expected))}")
    return counts, names


def verdict(counts, code, *, incomplete=0, skipped_outside_scope=True):
    if counts["fail"]:
        return "FAIL", "one or more cases failed"
    if counts["blocked"]:
        return "BLOCKED", "one or more cases were blocked"
    if incomplete or counts["partial"] or counts["xfail"] or (counts["skip"] and not skipped_outside_scope):
        return "INCOMPLETE", "comparison, coverage, or deviation review is incomplete"
    if code != 0:
        return "FAIL", f"command exited {code}"
    if not counts["pass"]:
        return "INCOMPLETE", "no cases completed with PASS"
    return "PASS", None


class Ledger:
    def __init__(self, run, mode, image=None):
        self.run, self.mode = run, mode
        self.evidence = run / "evidence"
        self.evidence.mkdir(exist_ok=True)
        self.logs = self.evidence / "logs"
        self.logs.mkdir()
        self.home_tmp = run / "tmp"
        self.home_tmp.mkdir()
        self.env = dict(os.environ, TMPDIR=str(self.home_tmp), PYTHONDONTWRITEBYTECODE="1")
        for key in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "GNUMAKEFLAGS", "MAKEFILES", "FIRMWARE_ELF"):
            self.env.pop(key, None)
        if image:
            home = run / "home"
            home.mkdir()
            self.env["HOME"] = str(home)
        self.doc = {"schema_version": 1, "run_directory": str(run), "mode": mode, "image_id": image,
                    "start_utc": utc_now(), "commands": {}, "tracks": {}, "closure": False,
                    "environment": {"platform": platform.platform(), "machine": platform.machine(),
                                    "python": sys.version, "root": str(ROOT),
                                    **{k: self.env.get(k) for k in ("PATH", "HOME", "TMPDIR", "VIRTUAL_ENV", "XDG_CACHE_HOME")}}}

    def command(self, name, argv, *, cwd=ROOT, missing=(), expect_report=None):
        argv = list(map(str, argv))
        log = self.logs / f"{name}.log"
        result = {"argv": argv, "cwd": str(cwd), "log": str(log), "exit_status": None}
        self.doc["commands"][name] = result
        start = time.monotonic()
        with log.open("xb") as stream:
            stream.write(("$ " + shlex.join(argv) + "\n").encode())
            stream.flush()
            if missing:
                result["blocked"] = "missing dependency: " + ", ".join(map(str, missing))
            else:
                print(f"Gate G [{name}]: {log}", flush=True)
                try:
                    result["exit_status"] = subprocess.run(argv, cwd=cwd, env=self.env,
                                                            stdout=stream, stderr=subprocess.STDOUT).returncode
                except FileNotFoundError as exc:
                    result["blocked"] = str(exc)
                except OSError as exc:
                    result["error"] = str(exc)
            stream.write(("\n" + (result.get("blocked") or result.get("error") or
                                    f"exit_status={result['exit_status']}") + "\n").encode())
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
        if expect_report is not None and not result.get("blocked"):
            try:
                parent, key = expect_report
                path = reported_path(log, parent, key)
                result[key] = artifact(path)
            except ERRORS as exc:
                result["report_error"] = str(exc)
        return result

    def track(self, name, commands=(), *, blocked=None, counts=None, incomplete=0, status=None, reason=None, **extra):
        refs = [self.doc["commands"][key] for key in commands]
        missing = next((r["blocked"] for r in refs if "blocked" in r), None)
        bad = next((r for r in refs if r["exit_status"] != 0 or "report_error" in r), None)
        if not status:
            if blocked or missing:
                status, reason = "BLOCKED", blocked or missing
            elif counts is not None:
                code = (bad["exit_status"] or 1) if bad else 0
                status, reason = verdict(counts, code, incomplete=incomplete)
            elif bad:
                status, reason = "FAIL", bad.get("report_error") or bad.get("error") or f"command exited {bad['exit_status']}"
            else:
                status = "PASS"
        row = {"status": status, "commands": list(commands), "reason": reason, **extra}
        if counts is not None:
            row.update(counts=counts, total=sum(counts.values()), incomplete_comparisons=incomplete)
        self.doc["tracks"][name] = row
        print(f"Gate G {status} {name}" + (f": {reason}" if reason else ""), flush=True)

    def snapshot(self, label):
        for suffix, args in (("head", ["rev-parse", "HEAD"]), ("status", ["status", "--short", "--branch"]),
                             ("submodules", ["submodule", "status", "--recursive"])):
            cmd = self.command(f"{label}-{suffix}", ["git", *args])
            require(cmd["exit_status"] == 0, f"source snapshot failed; see {cmd['log']}")
        head = provenance.checkout_revision(ROOT)
        names = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                        cwd=ROOT, env=self.env).split(b"\0")
        files = set(filter(None, map(os.fsdecode, names)))
        ignored = [name for name in files if not (ROOT / name).is_file() and not (ROOT / name).is_dir()]
        rows = {name: provenance.sha256(ROOT / name) for name in sorted(files) if (ROOT / name).is_file()}
        return {"head": head, "sources": rows, "missing": sorted(ignored)}

    def finish(self, required):
        for name in required:
            if name not in self.doc["tracks"]:
                self.track(name, blocked="not executed")
        states = {entry["status"] for entry in self.doc["tracks"].values()}
        status = next((value for value in ("FAIL", "BLOCKED", "INCOMPLETE") if value in states), "CANDIDATE")
        if self.mode == "unit" and status == "CANDIDATE":
            status = "UNIT_PASS"
        code = 0 if status in ("UNIT_PASS", "CANDIDATE") else 2 if status == "BLOCKED" else 1
        path = self.evidence / "gate-g-summary.json"
        self.doc.update(status=status, exit_status=code, end_utc=utc_now(),
                        ready_for_independent_review=status == "CANDIDATE")
        provenance.write_json(path, self.doc)
        print(f"Gate G {status}; ledger: {path}", flush=True)
        return code


def executable_missing(argv, env):
    return [str(name) for name in argv if not shutil.which(str(name), path=env.get("PATH"))]


def validated_result(command, key="results"):
    require(key in command, command.get("report_error") or command.get("blocked") or f"no result; see {command['log']}")
    path = Path(command[key]["path"])
    require(artifact(path) == command[key], f"changed report: {path}")
    return path, load_json(path)


def seal_check(path):
    require(path.with_suffix(".json.sha256").read_text().strip() == provenance.sha256(path), f"report seal mismatch: {path}")


def run_unit(ledger, make):
    unit = ledger.run / "unit"
    ledger.command("review-fix-unit", [*make, "review-fix-unit", f"BUILD_DIR={unit}"])
    ledger.command("orchestrator-controls", [sys.executable, "-B", __file__, "self-test"])
    ledger.track("unit", ("review-fix-unit", "orchestrator-controls"))


def run_tracks(ledger, args):
    run = ledger.run
    native, upstream, act = (run / name for name in ("native", "upstream", "act"))
    firmware = run / "firmware"
    sim = native / "obj/kv32_sim"
    sail = (args.sail_dir / "bin/sail_riscv_sim").resolve()
    py = [sys.executable, "-B"]
    make = [args.make, "--no-print-directory", f"PYTHON={sys.executable}", f"CXX={args.cxx}",
            f"VERILATOR={args.verilator}", f"CROSS_COMPILE={args.cross_compile}"]
    make_native = [*make, f"BUILD_DIR={native}", f"FIRMWARE_OUT={firmware}", f"PLATFORM_CONFIG={DEFAULT_CONFIG}",
                   "SIM_PARAMETERS="]
    sim_missing = executable_missing((args.make, args.verilator, args.cxx), ledger.env)
    compiler_missing = executable_missing((args.cross_compile + tool for tool in ("gcc", "objdump", "nm", "readelf")),
                                          ledger.env)
    reference_missing = executable_missing((sail,), ledger.env)
    for label, cmd, needed in (("make", [args.make, "--version"], args.make),
                               ("verilator", [args.verilator, "--version"], args.verilator),
                               ("cxx", [args.cxx, "--version"], args.cxx),
                               ("gcc", [args.cross_compile + "gcc", "--version"], args.cross_compile + "gcc"),
                               ("sail", [sail, "--version"], sail),
                               ("act", [sys.executable, "-c",
                                        "import importlib.metadata as m; print('act', m.version('act'))"], "act"),
                               ("ruby", ["ruby", "--version"], "ruby")):
        ledger.command("version-" + label, cmd, missing=executable_missing([needed], ledger.env))
    run_unit(ledger, make)
    ledger.command("lint", [*make_native, "lint"], missing=sim_missing)
    ledger.track("lint", ("lint",))
    # Keep the same regression inputs as `make test` without making the
    # independent architecture tracks depend on the unit self-tests passing.
    prepare = ledger.command("regression-inputs", [*make_native, "build", "compressed-test", "peripheral-test",
                                                   "ram-test", "m2-test", "firmware"],
                             missing=sim_missing + compiler_missing)
    results = report = None
    if prepare["exit_status"] != 0:
        ledger.track("regression", ("regression-inputs",))
    else:
        cmds = ("regression-inputs", "regression")
        run_cmd = ledger.command("regression", [*py, ROOT / "tests/run_tests.py", "--pipeline-version", 2,
                                                 "--sim", sim, "--build-dir", native,
                                                 "--firmware-elf", firmware / "kv32-firmware.elf", "--random-seed", 7],
                                 expect_report=(native, "results"))
        try:
            path, raw = validated_result(run_cmd)
            seal_check(path)
            counts, _ = inventory(raw["cases"], "name")
            if run_cmd["exit_status"] == 0:
                report = provenance.load_regression_results(path, build_dir=native)
                require(Path(report["sim"]) == sim, "unexpected regression simulator")
                results = path
            ledger.track("regression", cmds, counts=counts, results=run_cmd["results"])
        except ERRORS as exc:
            ledger.track("regression", cmds, status="FAIL", reason=str(exc))

    if results is None:
        ledger.track("m1-m2", blocked="requires a successful validated regression")
        ledger.track("sail", blocked="requires a successful validated regression")
    else:
        manifest_dir, diff = run / "manifest", run / "m1-m2"
        manifest_cmd = ledger.command("m1-manifest", [*py, __file__, "manifest", "--results", results, "--build-dir", native,
                                                       "--out-dir", manifest_dir], expect_report=(manifest_dir, "manifest"))
        pin = ledger.command("m1-pin", ["git", "cat-file", "-e", f"{M1}^{{commit}}"])
        m1_commands = ["m1-manifest", "m1-pin"]
        if manifest_cmd["exit_status"] != 0:
            ledger.track("m1-m2", m1_commands, status="FAIL", reason="could not regenerate regression fixtures")
        elif pin["exit_status"] != 0:
            ledger.track("m1-m2", m1_commands, blocked=f"fixed M1 Git object unavailable: {M1}")
        else:
            m1_compare(ledger, args, py, m1_commands, sim, manifest_dir, diff, manifest_cmd)
        command = ledger.command("sail", [*py, ROOT / "tests/run_sail_diff.py", "--results", results,
                                          "--build-dir", native, "--sail", sail, "--jobs", args.jobs],
                                 missing=reference_missing, expect_report=(native, "results"))
        if command.get("blocked"):
            ledger.track("sail", ("sail",))
        else:
            try:
                path, data = validated_result(command)
                require(data["suite"] == "kv32-sail-diff" and data["source_results"] == str(results) and
                        data["source_results_sha256"] == provenance.sha256(results), "Sail regression identity mismatch")
                counts, names = inventory(data["cases"], "name")
                omitted = data["unselected"]
                omitted_names = {row["name"] for row in omitted}
                require(len(omitted_names) == len(omitted) and not names & omitted_names and
                        names | omitted_names == {row["name"] for row in report["cases"]}, "incomplete Sail inventory")
                require(not any(row["reason"] in ("filter", "limit") for row in omitted), "filtered Sail result")
                require(data["counts"] == counts and data["total"] == sum(counts.values()) and
                        command["exit_status"] == data["exit_status"], "inconsistent Sail totals or exit")
                model_config = inside(data["sail_config"], path.parent)
                require(data["sail"] == str(sail) and data["sail_version"] == "0.16" and
                        data["sail_sha256"] == provenance.sha256(sail) and
                        data["sail_config_sha256"] == provenance.sha256(model_config), "Sail model/config identity mismatch")
                source_cases = {row["name"]: row for row in report["cases"]}
                unselected_runnable = sorted(name for name in omitted_names if "directory" in source_cases[name] and
                                             source_cases[name]["returncode"] in (0, 1))
                unknown_skips = []
                for row in data["cases"]:
                    if row["status"] == "skip":
                        p = source_cases[row["name"]]["invocation"]["parameters"]
                        if not any(p[key] is not None for key in ("fault", "reset_after_request", "reset_at_cycle", "irq_start")):
                            unknown_skips.append(row["name"])
                    if row["status"] == "pass":
                        require(row.get("termination_matched") is True and row.get("events_compared", 0) > 0,
                                f"Sail PASS without positive comparison and terminal evidence: {row['name']}")
                early = sum("first_incomparable" in row for row in data["cases"])
                require(data["incomplete_control_flow_cases"] == early, "inconsistent Sail termination count")
                ledger.track("sail", ("sail",), counts=counts, incomplete=early + len(unselected_runnable) + len(unknown_skips),
                             results=artifact(path), unselected=len(omitted), unselected_runnable=unselected_runnable,
                             unexpected_skips=unknown_skips, incomplete_control_flow_cases=early,
                             unselected_by_reason=dict(Counter(row["reason"] for row in omitted)),
                             events_compared=data["events_compared"], retirements_compared=data["retirements_compared"])
            except ERRORS as exc:
                ledger.track("sail", ("sail",), status="FAIL", reason=str(exc))

    run_upstream(ledger, args, make, py, upstream, sim_missing, compiler_missing)
    run_act(ledger, args, make, act, sim_missing + compiler_missing + reference_missing)


def m1_compare(ledger, args, py, commands, m2, manifest_dir, diff, manifest_cmd):
    try:
        manifest, data = validated_result(manifest_cmd, "manifest")
        source_doc = load_json(manifest_dir / "source.json")
        require(source_doc["manifest"] == artifact(manifest), "M1 input manifest identity mismatch")
        # The comparator freshly builds the pinned archive and accepts no external M1 binary.
        command = ledger.command("m1-m2", [*py, ROOT / "tests/run_m1_m2_diff.py", "--m2", m2,
                                           "--verilator", args.verilator, "--cxx", args.cxx,
                                           "--platform", DEFAULT_CONFIG, "--manifest", manifest, "--out-dir", diff],
                                 expect_report=(diff, "results"))
        commands.append("m1-m2")
        path, result = validated_result(command)
        require(result["manifest"] == str(manifest) and result["manifest_sha256"] == provenance.sha256(manifest),
                "M1 comparison did not use the regenerated manifest")
        counts, _ = inventory(result["cases"], "name", expected={row["name"] for row in data["cases"]})
        require(all(result["counts"].get(key, 0) == count for key, count in counts.items()) and
                result["exit_status"] == command["exit_status"], "inconsistent M1/M2 counts or exit")
        incomplete = 0
        for row in result["cases"]:
            decision = source_doc["selection"][row["name"]]
            require(artifact(Path(decision["elf"]["path"])) == decision["elf"], f"M1 ELF changed: {row['name']}")
            if "elf_sha256" in row:
                require(row["elf_sha256"] == decision["elf"]["sha256"], f"M1 ELF identity mismatch: {row['name']}")
            require(row["elf"] == decision["elf"]["path"] and row["expect_tohost"] == decision["expect_tohost"] and
                    row["args"] == decision["args"], f"M1 ELF path, oracle or arguments mismatch: {row['name']}")
            if decision["selection"] == "declared-skip":
                require(row["status"] == "skip", f"M1 input exclusion not reported as SKIP: {row['name']}")
            elif row["status"] == "skip":
                incomplete += 1
        simulators = result["simulators"]
        fixed = simulators["m1"]["build"]
        require(simulators["m2"]["path"] == str(m2), "incorrect M2 binary")
        if fixed is not None:
            require(fixed["revision"] == M1, "comparison did not use the pinned M1 revision")
            require(provenance.sha256(inside(simulators["m1"]["path"], diff)) == fixed["sim_sha256"],
                    "fixed M1 executable fingerprint mismatch")
            for key in ("archive", "log"):
                require(artifact(inside(fixed[key]["path"], diff)) == fixed[key], f"fixed M1 {key} fingerprint mismatch")
        else:
            require(not any(counts[key] for key in ("pass", "partial", "xfail")), "M1 comparison lacks fixed build identity")
        ledger.track("m1-m2", commands, counts=counts, incomplete=incomplete, results=artifact(path),
                     selection=artifact(manifest_dir / "source.json"), selection_counts=source_doc["counts"],
                     manifest=artifact(manifest), fixed_m1_revision=M1, fixed_m1_build=fixed)
    except ERRORS as exc:
        ledger.track("m1-m2", commands, status="FAIL", reason=str(exc))


def run_upstream(ledger, args, make, py, upstream, sim_missing, compiler_missing):
    from run_riscv_tests import EXCLUSIONS as ISA_EXCLUSIONS

    sim = upstream / "obj/kv32_sim"
    opts = [*make, f"BUILD_DIR={upstream}", f"PLATFORM_CONFIG={DEFAULT_CONFIG}", "SIM_PARAMETERS=",
            f"RISCV_TESTS_DIR={args.deps_dir.resolve() / 'riscv-tests'}"]
    build = ledger.command("upstream-sim", [*opts, "build"], missing=sim_missing)
    deps = args.deps_dir.resolve() / "riscv-tests"
    missing = compiler_missing + [str(p) for p in (deps / ".git", deps / "env/.git") if not p.exists()]
    compile_cmd = ledger.command("upstream-elfs", [*opts, "riscv-tests-elfs"], missing=missing,
                                 expect_report=(upstream / "riscv-tests", "manifest"))
    shared = ("upstream-sim", "upstream-elfs")
    for track, seed, req, rsp in (("upstream-zero", 1, 0, 0), ("upstream-stalled", 7, 3, 5)):
        if build["exit_status"] != 0 or compile_cmd["exit_status"] != 0:
            ledger.track(track, shared)
            continue
        cmds = list(shared)
        try:
            manifest, source = validated_result(compile_cmd, "manifest")
            command = ledger.command(track, [*py, ROOT / "tests/run_riscv_tests.py", "run", "--pipeline-version", 2,
                                             "--manifest", manifest, "--sim", sim, "--build-dir", upstream,
                                             "--seed", seed, "--req-stall", req, "--rsp-stall", rsp, "--jobs", args.jobs],
                                     expect_report=(upstream, "results"))
            cmds.append(track)
            path, report = validated_result(command)
            seal_check(path)
            expected = {item["test"]: item for item in source["tests"]}
            counts, _ = inventory(report["tests"], "test", expected=expected)
            input_path = inside(report["input_manifest"], path.parent)
            require(report["input_manifest_sha256"] == provenance.sha256(input_path) == provenance.sha256(manifest),
                    "upstream manifest snapshot identity differs")
            require(report["filter"] == "" and report["sim"] == str(sim) and
                    (report["seed"], report["req_stall"], report["rsp_stall"]) == (seed, req, rsp) and
                    report["build"] == provenance.load_build(sim, 2, build_dir=upstream).evidence(),
                    "incorrect upstream filter, binary, or stimulus")
            require(all(report[key] == counts[status] for key, status in (("passed", "pass"), ("failed", "fail"),
                                                                          ("skipped", "skip"))), "inconsistent upstream totals")
            for row in report["tests"]:
                if row["status"] == "skip":
                    require(row["reason"] == ISA_EXCLUSIONS[row["test"]], "unregistered ISA skip")
            ledger.track(track, cmds, counts=counts, results=artifact(path), manifest=artifact(manifest),
                         simulator=artifact(sim), stimulus={"seed": seed, "req_stall": req, "rsp_stall": rsp})
        except ERRORS as exc:
            ledger.track(track, cmds, status="FAIL", reason=str(exc))


def run_act(ledger, args, make, act, missing):
    source = args.deps_dir.resolve() / "riscv-arch-test"
    missing = [*missing, *(str(p) for p in (source / ".git",) if not p.exists())]
    command = ledger.command("act4", [*make, "arch-test", f"BUILD_DIR={act}", f"ACT_BUILD_DIR={act}",
                                    f"ACT_WORKDIR={act / 'act-work'}", f"ARCH_TEST_DIR={source}",
                                    f"SAIL_DIR={args.sail_dir.resolve()}", "EXTENSIONS=", "SIM_PARAMETERS=",
                                    f"ACT_JOBS={args.jobs}", f"ACT_MAKE_ARGS={'MISE= UV=' if args.image_id else ''}"],
                             missing=missing, expect_report=(act, "results"))
    if command.get("blocked"):
        ledger.track("act4", ("act4",))
        return
    try:
        path, report = validated_result(command)
        seal_check(path)
        require(report["suite"] == "kv32-act4", "incorrect ACT report suite")
        input_path = inside(report["input_manifest"], path.parent)
        source_doc = load_json(input_path)
        require(report["input_manifest_sha256"] == provenance.sha256(input_path) and
                source_doc["elf_origin"] == "generated" and source_doc["filter"] == "", "ACT input is filtered or not freshly generated")
        elfs = inside(source_doc["elf_dir"], act)
        for rel, digest in source_doc["elfs"].items():
            require(provenance.sha256(inside(elfs / rel, elfs)) == digest, f"ACT ELF identity changed: {rel}")
        counts, _ = inventory(report["tests"], "test", expected={Path(p).name for p in source_doc["elfs"]},
                              aliases={"known-deviation": "xfail"})
        require(report["passed"] == counts["pass"] and report["failed"] == counts["fail"] and
                len(report["known_deviations"]) == counts["xfail"], "inconsistent ACT totals")
        sim = act / "obj/kv32_sim"
        require(report["sim"] == str(sim) and report["build"] == provenance.load_build(sim, 2, build_dir=act).evidence(),
                "incorrect ACT simulator identity")
        ledger.track("act4", ("act4",), counts=counts, results=artifact(path), input_manifest=artifact(input_path))
    except ERRORS as exc:
        ledger.track("act4", ("act4",), status="FAIL", reason=str(exc))


def execute(run, args):
    mode = "unit" if args.action == "unit" else "full"
    ledger = Ledger(run, mode, args.image_id)
    required = ("unit",) if mode == "unit" else TRACKS
    try:
        initial = ledger.snapshot("start")
        ledger.doc["head"] = initial["head"]
        path = ledger.evidence / "source-manifest.sha256"
        with path.open("x") as stream:
            for name, digest in initial["sources"].items():
                stream.write(f"{digest}  {name}\n")
        ledger.doc["source_manifest"] = artifact(path)
        if mode == "unit":
            run_unit(ledger, [args.make, "--no-print-directory", f"PYTHON={sys.executable}"])
        else:
            run_tracks(ledger, args)
        final = ledger.snapshot("end")
        require(initial == final, "source tree changed during Gate G; results cannot be signed off")
        require((ledger.logs / "start-submodules.log").read_text().splitlines()[1:] ==
                (ledger.logs / "end-submodules.log").read_text().splitlines()[1:], "submodule state changed during Gate G")
        ledger.track("source-identity")
    except KeyboardInterrupt:
        ledger.track("orchestrator", status="INCOMPLETE", reason="run interrupted")
    except ERRORS as exc:
        ledger.track("orchestrator", status="FAIL", reason=str(exc))
    return ledger.finish(required)


def docker(run, args):
    """Launch the whole gate in one offline container, with no host-path replay."""
    ledger = Ledger(run, "docker-launch")
    inspect = ledger.command("image-inspect", [args.docker, "image", "inspect", "--format", "{{.Id}} {{.Architecture}}", args.image])
    if inspect["exit_status"] != 0:
        ledger.track("docker", ("image-inspect",), blocked="local toolchain image unavailable; no pull attempted")
        return ledger.finish(TRACKS)
    lines = Path(inspect["log"]).read_text().splitlines()
    matches = [line.split()[0] for line in lines if re.fullmatch(r"sha256:[a-f0-9]{64} amd64", line)]
    if len(matches) != 1:
        ledger.track("docker", ("image-inspect",), blocked="expected a locally installed amd64 toolchain image")
        return ledger.finish(TRACKS)
    image, container_root = matches[0], Path("/work/kv32")
    # Bind the output directory separately. The mountpoint is a fresh, empty
    # child while the wrapper retains its own logs even if Docker cannot start.
    target = run / "container"
    target.mkdir()
    container_mount = container_root / run.relative_to(ROOT) / "container"
    command = ledger.command("docker", [args.docker, "run", "--rm", "--pull=never", "--network", "none",
                                      "--platform", "linux/amd64", "--user", f"{os.getuid()}:{os.getgid()}",
                                      "-v", f"{ROOT}:{container_root}:ro", "-v", f"{target}:{container_mount}",
                                      "-w", container_root, image, "python3", "-B", "tests/run_gate_g.py", "run",
                                      "--docker-mounted-root", "--build-dir", container_mount, "--image-id", image,
                                      "--sail-dir", "/opt/sail", "--cxx", "g++", "--cross-compile", args.cross_compile,
                                      "--jobs", args.jobs])
    inner = target / "evidence/gate-g-summary.json"
    try:
        data = load_json(inner)
        require(data["mode"] == "full" and data["image_id"] == image and data["closure"] is False and
                data["run_directory"] == str(container_mount) and data["exit_status"] == command["exit_status"],
                "container ledger does not match the executed invocation")
        require(all(value["status"] in ("PASS", "FAIL", "BLOCKED", "INCOMPLETE") for value in data["tracks"].values()),
                "invalid container track verdict")
        ledger.doc["container_ledger"] = {**artifact(inner), "execution_path": str(container_mount / inner.relative_to(target))}
        ledger.doc["image_id"] = image
        ledger.doc["container_environment"] = data["environment"]
        if "source_manifest" in data:
            rel = Path("evidence/source-manifest.sha256")
            source, copy = target / rel, run / rel
            require(data["source_manifest"]["path"] == str(container_mount / rel) and
                    data["source_manifest"]["sha256"] == provenance.sha256(source), "container source manifest differs")
            with copy.open("xb") as stream:
                stream.write(source.read_bytes())
            ledger.doc.update(head=data["head"], source_manifest=artifact(copy))
        ledger.doc["tracks"].update(data["tracks"])
        ledger.doc["container_commands"] = data["commands"]
        ledger.track("docker", ("image-inspect", "docker"), status="PASS", reason="container ledger validated; track verdicts preserved")
    except ERRORS as exc:
        status = "FAIL" if inner.exists() or command["exit_status"] not in (None, 125, 126, 127) else "BLOCKED"
        ledger.track("docker", ("image-inspect", "docker"), status=status, reason=str(exc))
    return ledger.finish(TRACKS)


class Controls(unittest.TestCase):
    def test_manifest_uses_fixture_tohost_not_dut_summary(self):
        cfg = regression.Config.load(DEFAULT_CONFIG)
        replay = FixtureReplay.__new__(FixtureReplay)
        replay.cfg = cfg
        replay.timings, replay.original, replay.decisions, replay.cases = {}, {}, {}, []
        for expected, wrong_dut_value in ((1, 37), (37, 1)):
            with self.subTest(expected=expected):
                code = regression.Code(cfg.text)
                code.finish(cfg, expected)
                name = f"fixture-{expected}"
                replay.results = [{"name": name, "status": "pass"}]
                replay.original[name] = {"summary": {"tohost_value": wrong_dut_value}, "command": [None] * 7,
                                         "invocation": {"elf": {"path": "program.elf"}, "parameters": {
                                             "fault": None, "fault_addr": None, "irq_start": None, "irq_end": None,
                                             "reset_after_request": None, "reset_at_cycle": None, "reset_cycles": 2}}}
                replay.timings[name] = None
                replay.with_oracle(name, regression.fixture(cfg, code))
                self.assertEqual(replay.cases[-1]["expect_tohost"], expected)

    def test_m2_calibrated_carry_fixture_marked_declared_skip(self):
        cfg = regression.Config.load(DEFAULT_CONFIG)
        replay = FixtureReplay.__new__(FixtureReplay)
        replay.cfg = cfg
        replay.timings, replay.original, replay.decisions, replay.cases = {}, {}, {}, []
        for name, expect_skip in (("csr_mcycle_low_write_at_carry", True), ("ordinary_fixture", False)):
            with self.subTest(name=name):
                replay.results = [{"name": name, "status": "pass"}]
                replay.original[name] = {"command": [None] * 7,
                                         "invocation": {"elf": {"path": "program.elf"}}}
                replay.selection(name, 1, "test")
                if expect_skip:
                    self.assertEqual(replay.decisions[name]["selection"], "declared-skip")
                    self.assertEqual(replay.cases[-1]["skip_reason"], M2_CALIBRATED_M1_SKIPS[name])
                    self.assertIn("manifest", replay.decisions[name]["reason"])
                else:
                    self.assertEqual(replay.decisions[name]["selection"], "compare")
                    self.assertNotIn("skip_reason", replay.cases[-1])

    def test_no_old_or_ambiguous_result_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            exact = parent / "results.json"
            exact.write_text("{}")
            log = parent / "run.log"
            log.write_text(json.dumps({"results": str(exact)}) + "\n")
            self.assertEqual(reported_path(log, parent), exact)
            log.write_text("no result\n")
            with self.assertRaisesRegex(ValueError, "expected exactly one"):
                reported_path(log, parent)
            log.write_text(f"Results: {exact}\nResults: {exact}\n")
            with self.assertRaisesRegex(ValueError, "expected exactly one"):
                reported_path(log, parent)
            log.write_text("Results: /old/results.json\n")
            with self.assertRaisesRegex(ValueError, "outside expected fresh directory"):
                reported_path(log, parent)

    def test_incomplete_nonclosure_even_with_zero_exit(self):
        counts = {**dict.fromkeys(COUNTS, 0), "pass": 1, "skip": 1}
        self.assertEqual(verdict(counts, 0)[0], "PASS")
        self.assertEqual(verdict(counts, 0, incomplete=1)[0], "INCOMPLETE")
        for status, expected in (("partial", "INCOMPLETE"), ("xfail", "INCOMPLETE"),
                                 ("fail", "FAIL"), ("blocked", "BLOCKED")):
            with self.subTest(status=status):
                self.assertEqual(verdict({**counts, status: 1}, 0)[0], expected)
        self.assertEqual(verdict(counts, 1)[0], "FAIL")

    def test_inventory_rejects_hidden_and_duplicate_cases(self):
        baseline = [{"test": "control", "status": "pass"}]
        self.assertEqual(inventory(baseline, "test", expected={"control"})[0]["pass"], 1)
        with self.assertRaisesRegex(ValueError, "case inventory differs"):
            inventory(baseline, "test", expected={"control", "omitted"})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            inventory(baseline * 2, "test")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "unit", "docker", "manifest", "self-test"))
    parser.add_argument("--build-dir", type=Path)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--make", default="make")
    parser.add_argument("--verilator", default="verilator")
    parser.add_argument("--cxx", default="clang++")
    parser.add_argument("--cross-compile", default="riscv32-unknown-elf-")
    parser.add_argument("--deps-dir", type=Path, default=ROOT / "deps")
    parser.add_argument("--sail-dir", type=Path, default=ROOT / "deps/sail-0.16")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--docker", default="docker")
    parser.add_argument("--image", default="kv32-toolchains:local")
    parser.add_argument("--image-id", help=argparse.SUPPRESS)
    parser.add_argument("--docker-mounted-root", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.action == "self-test":
            return int(not unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Controls)).wasSuccessful())
        require(args.build_dir is not None and args.jobs > 0, "an explicit BUILD_DIR and positive job count are required")
        if args.action == "manifest":
            require(args.results is not None and args.out_dir is not None, "manifest requires --results and --out-dir")
            build, results, out = (path.resolve() for path in (args.build_dir, args.results, args.out_dir))
            gate_root = next((p for p in out.parents if p.parent == ROOT / "build" and p.name.startswith("gate-g-")), None)
            require(gate_root is not None, "manifest output must be under this run's build/gate-g-* directory")
            inside(build, gate_root)
            inside(results, build)
            generate_manifest(results, build, out)
            return 0
        if args.docker_mounted_root:
            run = args.build_dir.resolve()
            require(args.action == "run" and args.image_id and run.name == "container" and
                    run.parent.parent == ROOT / "build" and run.parent.name.startswith("gate-g-") and
                    not any(run.iterdir()), "invalid or nonempty Docker mount")
        else:
            run = fresh_root(args.build_dir)
        return docker(run, args) if args.action == "docker" else execute(run, args)
    except ERRORS as exc:
        parser.exit(2, f"Gate G: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
