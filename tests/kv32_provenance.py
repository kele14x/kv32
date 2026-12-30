"""Build-time and per-invocation identity for KV32 acceptance tools."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess

ROOT = Path(__file__).resolve().parents[1]
M1_REVISION = "6634fdbc1f3da8d1bea8595feb1ade5247608c80"
RUN_ID_ENV = "KV32_RUN_ID"
BUILD_SCHEMA = 1
GENERATED = ("kv32_config.h", "kv32_config.svh", "platform.json")


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def read_json(path):
    doc = json.loads(Path(path).read_text(), object_pairs_hook=unique_object)
    if not isinstance(doc, dict):
        raise ValueError(f"expected JSON object: {path}")
    return doc


def write_json(path, value):
    with Path(path).open("x") as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=30)


def checkout_revision(root):
    root = Path(root).resolve()
    try:
        actual = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").strip())).resolve()
    except subprocess.SubprocessError as exc:
        raise ValueError(f"not a Git checkout: {root}") from exc
    if actual != root:
        raise ValueError(f"Git root {actual} is not checkout {root}")
    return git(root, "rev-parse", "HEAD").decode().strip()


def tool_identity(*paths):
    inputs = {str(Path(path).resolve().relative_to(ROOT)): sha256(path) for path in paths}
    return {"sources": inputs, "sha256": digest_json(inputs)}


def verify_tool_identity(identity):
    inputs = identity["sources"]
    if not inputs or identity["sha256"] != digest_json(inputs):
        raise ValueError("invalid runner source identity")
    for path, expected in inputs.items():
        source = (ROOT / path).resolve()
        if not source.is_relative_to(ROOT) or not source.is_file() or sha256(source) != expected:
            raise ValueError(f"runner input changed since execution: {path}")


def build_sidecar(sim):
    sim = Path(sim)
    return sim.with_name(sim.name + ".build.json")


def _signature(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class Build:
    def __init__(self, sim, version, manifest):
        self.sim = Path(sim).resolve()
        self.pipeline_version = version
        self.signature = _signature(self.sim)
        self.manifest = manifest
        self.sha256 = sha256(self.sim)
        if manifest and self.sha256 != manifest["sim_sha256"]:
            raise ValueError("simulator binary hash differs from build manifest")
        self.check_binary()

    def check_binary(self):
        if self.signature != _signature(self.sim):
            raise ValueError("simulator binary changed during the run")

    def evidence(self):
        if not self.manifest:
            return {"pipeline_version": 1, "mode": "explicit legacy M1", "sim_sha256": self.sha256}
        return self.manifest


def load_build(sim, pipeline_version, *, build_dir=None):
    """Resolve an executable and verify M2's adjacent build-time record.

    build_dir, when supplied, is the expected simulator build (not a results directory).
    M1 is a separate, explicit legacy path without synthesized provenance.
    """
    sim = Path(sim).resolve()
    if not os.access(sim, os.X_OK):
        raise ValueError(f"simulator is not executable: {sim}")
    if type(pipeline_version) is not int or pipeline_version not in (1, 2):
        raise ValueError("select pipeline_version explicitly (1 or 2)")
    if pipeline_version == 1:
        if build_sidecar(sim).exists():
            raise ValueError("M2 build manifest cannot be used as legacy M1")
        return Build(sim, 1, None)
    path = build_sidecar(sim)
    if not path.is_file():
        raise ValueError(f"M2 build manifest missing: {path}; rebuild with make build")
    manifest = read_json(path)
    inputs = manifest["inputs"]
    if (manifest["schema_version"] != BUILD_SCHEMA or manifest["pipeline_version"] != 2
            or not inputs["sources"] or manifest["build_id"] != digest_json(inputs)):
        raise ValueError("invalid M2 build identity")
    directory = sim.parent.parent
    if build_dir is not None and directory != Path(build_dir).resolve():
        raise ValueError("simulator is not from the explicitly selected build directory/configuration")
    if inputs["head"] != checkout_revision(ROOT):
        raise ValueError("simulator was built from a different KV32 HEAD")
    for name, expected in inputs["sources"].items():
        source = ROOT / name
        if not source.is_file() or sha256(source) != expected:
            raise ValueError(f"compiled source changed since simulator build: {name}")
    config = Path(inputs["config_source"])
    if not config.is_absolute():
        config = ROOT / config
    if not config.is_file() or sha256(config) != inputs["config_sha256"]:
        raise ValueError("build configuration source changed since simulator build")
    for name in GENERATED:
        file = directory / "generated" / name
        if not file.is_file() or sha256(file) != inputs["generated"][name]:
            raise ValueError(f"generated configuration differs from simulator build: {name}")
    if read_json(directory / "generated" / "platform.json") != inputs["config"]:
        raise ValueError("invalid build configuration values")
    return Build(sim, 2, manifest)


_DEFAULTS = {"seed": 1, "max_cycles": 1_000_000, "req_stall": 0, "rsp_stall": 0,
             "reset_cycles": 2, "bus_noise": False, "fault": None, "fault_addr": None,
             "reset_after_request": None, "reset_at_cycle": None, "rand_init": None,
             "irq_start": None, "irq_end": None, "irq_ctrl": None,
             "test_tohost": None, "trace": None}


def _parameters(command, config):
    params = dict(_DEFAULTS, test_tohost=config.get("test_tohost"))
    summary = None
    options = iter(command[1:])
    seen = set()
    for option in options:
        if option.startswith("+verilator+"):
            continue  # Recorded verbatim in command; not a guest execution option.
        if not option.startswith("--") or option in seen:
            raise ValueError(f"invalid or duplicate execution option {option}")
        seen.add(option)
        key = option[2:].replace("-", "_")
        try:
            value = next(options)
        except StopIteration as exc:
            raise ValueError(f"missing value for {option}") from exc
        if key == "summary":
            summary = Path(value)
        elif key in ("elf", "trace", "fault"):
            params[key] = value
        elif key == "bus_noise" and value in ("0", "1"):
            params[key] = value == "1"
        elif key in _DEFAULTS or key == "tohost":
            params["test_tohost" if key == "tohost" else key] = int(value, 16 if value.lower().startswith("0x") else 10)
        else:
            raise ValueError(f"unknown execution option {option}")
    if summary is None or not params.get("elf"):
        raise ValueError("identity-bearing invocation needs --elf and --summary")
    return params, summary


def _verify_summary(report, returncode, build, params, run_id):
    def require(key, expected):
        if key not in report or type(report[key]) is not type(expected) or report[key] != expected:
            raise ValueError(f"summary {key} mismatch: expected {expected!r}, got {report.get(key)!r}")

    if build.pipeline_version == 2 or "pipeline_version" in report:
        require("pipeline_version", build.pipeline_version)
    require("schema_version", 1)
    if returncode < 0:
        raise ValueError(f"simulator terminated by signal {-returncode}")
    require("exit_status", returncode)
    if build.pipeline_version == 2:
        require("run_id", run_id)
        require("build_id", build.manifest["build_id"])
        cfg = build.manifest["inputs"]["config"]
        for key in ("clock_hz", "uart_div"):
            require(key, cfg[key])
    for key, value in params.items():
        if build.pipeline_version == 1 and (key in ("irq_ctrl", "trace") or (key == "test_tohost" and value is None)):
            continue
        require(key, value)


class Invocation:
    """Bind an exact command and ELF to a fresh summary; a legacy M1 run has no nonce."""
    def __init__(self, command, build):
        self.command = list(map(str, command))
        self.build = build
        if Path(self.command[0]).resolve() != build.sim:
            raise ValueError("invocation simulator differs from selected build")
        build.check_binary()
        self.params, self.summary = _parameters(self.command, (build.manifest or {}).get("inputs", {}).get("config", {}))
        self.elf = Path(self.params["elf"])
        self.trace = Path(self.params["trace"]) if self.params["trace"] else None
        for path in (self.summary, self.trace):
            if path is not None and (path.exists() or path.is_symlink()):
                raise ValueError(f"refusing stale invocation output: {path}")
        self.elf_sha256 = sha256(self.elf)
        self.run_id = secrets.token_hex(16)
        self.env = dict(os.environ, **{RUN_ID_ENV: self.run_id})
        self.returncode = None

    def validate(self, returncode):
        self.returncode = returncode
        self.build.check_binary()
        if sha256(self.elf) != self.elf_sha256:
            raise ValueError("ELF content changed during simulator invocation")
        if not self.summary.is_file():
            raise ValueError("no simulator summary (assertion, crash or CLI error)")
        report = read_json(self.summary)
        _verify_summary(report, returncode, self.build, self.params, self.run_id)
        if self.trace is not None and not self.trace.is_file():
            raise ValueError("missing simulator trace")
        return report

    def evidence(self):
        def artifact(path):
            return {"path": str(path), "sha256": sha256(path)} if path is not None and path.is_file() else None

        return {"run_id": self.run_id, "sim_sha256": self.build.sha256, "returncode": self.returncode,
                "parameters": self.params, "elf": {"path": str(self.elf), "sha256": self.elf_sha256},
                "summary": artifact(self.summary), "trace": artifact(self.trace)}


def seal_regression_results(path):
    path = Path(path)
    with path.with_suffix(".json.sha256").open("x") as output:
        output.write(sha256(path) + "\n")


def load_regression_results(results_path, *, build_dir=None):
    """Validate a specific complete M2 regression result and all runnable artifacts."""
    path = Path(results_path).resolve()
    report = read_json(path)
    if (report.get("suite") != "kv32-rv32ia" or report.get("pipeline_version") != 2
            or report.get("provenance_schema") != 1 or "build" not in report):
        raise ValueError("results lack M2 build/runtime provenance; rerun the regression")
    if path.name != "results.json" or path.parent != Path(report["run_directory"]).resolve():
        raise ValueError("results do not belong to their declared unique run directory")
    seal = path.with_suffix(".json.sha256")
    if not seal.is_file() or seal.read_text().strip() != sha256(path):
        raise ValueError("regression report hash mismatch or missing seal")
    build = load_build(report["sim"], 2, build_dir=build_dir)
    cfg = build.manifest["inputs"]["config"]
    if build.evidence() != report["build"] or build.sha256 != report["sim_sha256"] or cfg != report["config"]:
        raise ValueError("regression build/configuration identity mismatch")
    cases = report["cases"]
    if (not cases or report["failed"] != 0 or report["exit_status"] != 0 or report["passed"] != len(cases)
            or any(case.get("status") != "pass" for case in cases)
            or len({case["name"] for case in cases}) != len(cases)):
        raise ValueError("regression result is incomplete, failed or has inconsistent case counts")
    seen = set()
    for case in cases:
        if "directory" not in case:
            continue  # Inventory, coverage and explicitly rejected CLI commands.
        directory = Path(case["directory"])
        if directory != path.parent / case["name"] or directory.resolve() != directory:
            raise ValueError(f"case is outside the declared run directory: {case['name']}")
        evidence = case["invocation"]
        run_id = evidence["run_id"]
        command = case["command"]
        params, summary = _parameters(command, cfg)
        if (not run_id or run_id in seen or Path(command[0]).resolve() != build.sim
                or evidence["sim_sha256"] != build.sha256 or case["returncode"] != evidence["returncode"]
                or params != evidence["parameters"] or summary != directory / "summary.json"
                or params["trace"] != str(directory / "trace.jsonl") or params["elf"] != str(directory / "program.elf")):
            raise ValueError(f"case invocation binding mismatch: {case['name']}")
        seen.add(run_id)
        for key, expected in (("elf", directory / "program.elf"), ("trace", directory / "trace.jsonl"), ("summary", summary)):
            artifact = evidence[key]
            if artifact["path"] != str(expected) or expected.resolve() != expected or sha256(expected) != artifact["sha256"]:
                raise ValueError(f"case {key} fingerprint mismatch: {case['name']}")
        raw_summary = read_json(summary)
        if raw_summary != case["summary"]:
            raise ValueError(f"case summary differs from regression report: {case['name']}")
        _verify_summary(raw_summary, case["returncode"], build, params, run_id)
    if not seen:
        raise ValueError("regression report contains no identity-bearing simulator invocations")
    verify_tool_identity(report["fixture_generator"])
    argv = report["execution_argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("invalid regression runner execution arguments")
    firmware = report.get("firmware_input")
    if firmware is not None and sha256(firmware["path"]) != firmware["sha256"]:
        raise ValueError("firmware input hash differs from regression execution")
    return report
