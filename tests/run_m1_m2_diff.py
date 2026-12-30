#!/usr/bin/env python3
"""Gate G: compare KV32 M1/M2 architectural events, not simulator timing.

Pass ELF paths directly, or use --manifest with e.g.:
  {"cases": [{"name": "alu", "elf": "alu.elf", "args": ["--seed", "7"]},
             {"elf": "trap.elf", "expect_tohost": 2},
             {"elf": "timer.elf", "skip_reason": "mtime read is not boundary-aligned"}]}
Paths in a manifest are relative to the manifest. The default expected tohost
word is 1; set a nonzero alternative for a deliberately failing guest.
There is no architecture-mapped input replay interface in the two simulators.
Declare known timing-dependent fixtures in the manifest, especially if they can
hang without their original inputs. A skip never counts as a comparison pass.
"""

import argparse
from collections import Counter, deque
import hashlib
from itertools import zip_longest
import json
import math
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

import kv32_provenance as provenance

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "G-m1-m2"
EVENT_FIELDS = dict.fromkeys(("pc_before pc_after insn rs1_data rs2_data rd_data mem_addr mem_rdata "
                              "mem_wdata csr_rdata csr_wdata trap_cause trap_tval mstatus mepc mcause mtval").split(), 32)
for bits, fields in ((1, "valid insn_valid rd_write mem_valid csr_valid csr_read csr_write"),
                     (2, "kind"), (3, "mem_kind"), (4, "mem_rmask mem_wmask"),
                     (5, "rs1_addr rs2_addr rd_addr"), (12, "csr_addr"), (64, "order")):
    EVENT_FIELDS.update(dict.fromkeys(fields.split(), bits))
EVENT_FIELDS = {"event_" + name: bits for name, bits in EVENT_FIELDS.items()}
ARCH_FIELDS = ("epoch", *sorted(EVENT_FIELDS))
BUS_TIMING = ("fetch_accept_cycle", "mem_accept_cycle", "mem_complete_cycle",
              "mem_write_accept_cycle", "mem_write_complete_cycle")
BUS_FIELDS = {1: BUS_TIMING, 2: (*BUS_TIMING, "ex_accept_cycle", "mem_present_cycle")}
TRACE_FIELDS = {version: {**EVENT_FIELDS, **dict.fromkeys((*bus, "epoch", "cycle", "epoch_start_cycle"), 64)}
                for version, bus in BUS_FIELDS.items()}
COUNTS = ("retirements", "exceptions", "interrupts")
SNAPSHOTS = ("mstatus", "mepc", "mcause", "mtval")
STATUS = {0: "pass", 1: "fail", 2: "error", 3: "timeout"}
BUS_COUNTS = ("accepted_requests", "completed_responses", "outstanding_requests", "cancelled_requests",
              "faulted_requests", "error_responses", "fetch_accepted_requests", "fetch_completed_responses")
SAFE_OPTIONS = {"--seed", "--max-cycles", "--req-stall", "--rsp-stall", "--bus-noise",
                "--reset-cycles", "--rand-init", "--tohost"}
EXCLUDED_OPTIONS = {
    "irq": {"--irq-start", "--irq-end", "--irq-ctrl"},
    "reset": {"--reset-after-request", "--reset-at-cycle"},
    "fault": {"--fault", "--fault-addr"},
}
EXCLUSIONS = {
    "irq": "IRQ input is not mapped to a common architectural boundary",
    "reset": "runtime reset is tied to a physical cycle or bus request",
    "fault": "injected error is not mapped to a dynamic instruction/halfword/AMO phase; address alone is not a replay mapping",
    "counter": "cycle/time CSR sample is not mapped to a common architectural boundary",
    "timer": "live mtime read or timer-compare write uses an unaligned time base",
    "uart_status": "UART status samples transmitter progress at a physical cycle",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def uint(value, bits=64):
    return type(value) is int and 0 <= value < (1 << bits)


def number(value):
    if isinstance(value, str):
        return int(value, 16 if value.lower().startswith("0x") else 10)
    return value


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def load_json(path):
    return json.loads(path.read_text(), object_pairs_hook=unique_object)


def dump_json(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")


def digest_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def cases_from(args):
    if args.manifest:
        manifest = load_json(args.manifest)
        require(isinstance(manifest, dict) and isinstance(manifest.get("cases"), list), "manifest needs a cases array")
        base, entries = args.manifest.resolve().parent, manifest["cases"]
    else:
        base = Path.cwd()
        entries = [{"elf": str(path), "expect_tohost": args.expect_tohost} for path in args.elf]
    seen = set()
    for case in entries:
        require(isinstance(case, dict) and not case.keys() - {"name", "elf", "args", "expect_tohost", "skip_reason"},
                "invalid manifest case keys")
        require(isinstance(case.get("elf"), str) and case["elf"], "case needs an ELF path")
        elf = (base / case["elf"]).resolve()
        name, options = case.get("name", elf.stem), case.get("args", [])
        expected, declared = number(case.get("expect_tohost", 1)), case.get("skip_reason")
        require(isinstance(name, str) and name.strip() and name not in seen, f"invalid or duplicate case name: {name!r}")
        seen.add(name)
        require(uint(expected, 32) and expected != 0, f"{name}: expect_tohost must be a nonzero uint32")
        require(declared is None or isinstance(declared, str) and declared.strip(), f"{name}: empty/invalid skip_reason")
        require(isinstance(options, list) and len(options) % 2 == 0 and
                all(isinstance(s, str) and s for s in options), f"{name}: args must be option/value pairs")
        flags = set(options[::2])
        require(len(flags) == len(options) // 2, f"{name}: duplicate simulator option")
        unsupported = flags - SAFE_OPTIONS - set().union(*EXCLUDED_OPTIONS.values())
        require(not unsupported, f"{name}: unsupported simulator options {sorted(unsupported)}")
        skips = {key: EXCLUSIONS[key] for key, options in EXCLUDED_OPTIONS.items() if flags & options}
        if declared:
            skips["manifest"] = declared
        yield {"name": name, "elf": str(elf), "args": case.get("args", []), "expect_tohost": expected}, skips


def read_summary(path, status, version, elf, cfg):
    summary = load_json(path)
    require(isinstance(summary, dict), "summary is not an object")
    require(type(summary.get("schema_version")) is int and summary["schema_version"] == 1, "invalid summary schema")
    require(type(summary.get("exit_status")) is int and summary["exit_status"] == status and
            status in STATUS and summary.get("outcome") == STATUS[status], "process/summary status or outcome mismatch")
    require(status in (0, 1), f"simulator {STATUS[status]}: {summary.get('message', '')}")
    reported = summary.get("pipeline_version", 1)
    require(type(reported) is int and reported == version, f"expected pipeline version {version}, got {reported}")
    require(summary.get("elf") == elf, "summary ELF differs from the input image")
    require(summary.get("clock_hz") == cfg["clock_hz"] and summary.get("uart_div") == cfg["uart_div"],
            "summary platform clock/UART configuration differs from --platform")
    for key in (*COUNTS, "cycles", "resets", "reset_cycles", "uart_completed_frames", "uart_frame_errors", "uart_aborted_frames"):
        require(uint(summary.get(key)), f"missing/invalid summary {key}")
    require(2 <= summary["reset_cycles"] < summary["cycles"] and summary["resets"] == 0,
            "invalid reset timing or unexpected runtime reset")
    require(all(key in summary and summary[key] is None for key in (
        "irq_start", "irq_end", "fault", "fault_addr", "reset_after_request", "reset_at_cycle", "reset_point")),
        "unexpected or missing external-input configuration in summary")
    addr, value = summary.get("test_tohost"), summary.get("tohost_value")
    require(uint(addr, 32) and addr % 4 == 0 and cfg["ram_base"] <= addr <= cfg["ram_base"] + cfg["ram_bytes"] - 4,
            "missing/invalid tohost address")
    require(uint(value, 32) and value != 0 and (value == 1) == (status == 0), "tohost value contradicts outcome")
    for key in ("uart_tx_bytes", "uart_decoded_bytes"):
        require(isinstance(summary.get(key), list) and all(uint(byte, 8) for byte in summary[key]), f"invalid {key}")
    require(type(summary.get("uart_pending")) is bool, "missing/invalid uart_pending")
    return summary


def lane_word_mask(mask):
    return sum(0xff << (8 * lane) for lane in range(4) if mask & (1 << lane))


def validate_event(row, previous, summary, version, reset_pc):
    fields = TRACE_FIELDS[version]
    require(isinstance(row, dict), "event is not an object")
    missing, extra = fields.keys() - row.keys(), row.keys() - fields.keys()
    require(not missing and not extra, f"event field set: missing {sorted(missing)}, extra {sorted(extra)}")
    for key, bits in fields.items():
        require(uint(row[key], bits), f"invalid {key} (expected uint{bits})")
    start, cycle = row["epoch_start_cycle"], row["cycle"]
    require(row["epoch"] == 0 and start == summary["reset_cycles"], "unexpected epoch or epoch start")
    require((previous["cycle"] if previous else start) < cycle <= summary["cycles"], "invalid event cycle sequence")
    require(all(row[key] == 0 or start < row[key] <= cycle for key in BUS_FIELDS[version]),
            "bus timing outside event epoch/span")
    require(row["event_order"] == (previous["event_order"] + 1 if previous else 0), "noncontiguous event order")
    require(row["event_pc_before"] == (previous["event_pc_after"] if previous else reset_pc), "architectural PC discontinuity")
    kind = row["event_kind"]
    require(row["event_valid"] == 1 and kind in (0, 1, 2), "invalid event kind/valid")
    require((kind != 0 or row["event_insn_valid"]) and (kind != 2 or not row["event_insn_valid"]) and
            (row["event_insn_valid"] or row["event_insn"] == 0), "invalid instruction payload")
    require((kind == 0 and 0 < row["event_rd_addr"] if row["event_rd_write"] else
             row["event_rd_addr"] == row["event_rd_data"] == 0), "invalid destination effect")
    require(kind == 0 or not (row["event_csr_valid"] or row["event_mem_rmask"] or row["event_mem_wmask"]),
            "trap carries explicit CSR or successful memory effects")
    for group, flag, fields in (("CSR", "csr_valid", "csr_addr csr_read csr_write csr_rdata csr_wdata"),
                                 ("memory", "mem_valid", "mem_kind mem_addr mem_rmask mem_wmask mem_rdata mem_wdata"),
                                 ("CSR read", "csr_read", "csr_rdata"), ("CSR write", "csr_write", "csr_wdata"),
                                 ("memory read", "mem_rmask", "mem_rdata"), ("memory write", "mem_wmask", "mem_wdata")):
        require(row["event_" + flag] or all(row["event_" + key] == 0 for key in fields.split()), f"inactive {group} payload")
    if version == 2:
        for mode in ("r", "w"):
            mask = lane_word_mask(row[f"event_mem_{mode}mask"])
            require(row[f"event_mem_{mode}data"] & ~mask == 0, f"M2 raw trace has nonzero inactive {mode}data lane")


def timing_dependency(row, cfg):
    if row["event_kind"] == 2:
        return "irq"
    if row["event_csr_read"]:
        addr = row["event_csr_addr"]
        if addr in (0xB00, 0xB80, 0xC00, 0xC80, 0xC01, 0xC81):
            return "counter"
        if addr == 0x344:
            return "irq"  # mip can sample MEIP/MTIP before an interrupt is taken.
    addr = row["event_mem_addr"]
    if ((row["event_mem_rmask"] and addr in (cfg["mtime_addr"], cfg["mtime_addr"] + 4)) or
            (row["event_mem_wmask"] and addr in (cfg["mtimecmp_addr"], cfg["mtimecmp_addr"] + 4))):
        return "timer"
    if row["event_mem_rmask"] and addr == cfg["uart_status_addr"]:
        return "uart_status"
    return None


class Trace:
    """Stream validated events and replay only state observable from the trace."""

    def __init__(self, path, summary, version, cfg, mutations=None):
        self.path, self.summary, self.version, self.cfg = path, summary, version, cfg
        self.mutations = mutations or {}
        self.last = None
        self.length = 0
        self.counts = [0, 0, 0]
        self.gprs, self.csr_writes, self.ram, self.uart = [0] * 32, {}, {}, []
        self.reservation = None

    def __iter__(self):
        with self.path.open() as stream:
            for lineno, line in enumerate(stream, 1):
                try:
                    row = json.loads(line, object_pairs_hook=unique_object)
                    row.update(self.mutations.get(lineno - 1, {}))
                    validate_event(row, self.last, self.summary, self.version, self.cfg["reset_pc"])
                except ValueError as exc:
                    raise ValueError(f"{self.path}:{lineno}: {exc}") from exc
                if self.version == 1:
                    for mode in ("r", "w"):
                        row[f"event_mem_{mode}data"] &= lane_word_mask(row[f"event_mem_{mode}mask"])
                self.last = row
                self.length += 1
                self.counts[row["event_kind"]] += 1
                if row["event_rd_write"]:
                    self.gprs[row["event_rd_addr"]] = row["event_rd_data"]
                if row["event_csr_write"]:
                    self.csr_writes[f"0x{row['event_csr_addr']:03x}"] = row["event_csr_wdata"]
                addr, mask, data = (row["event_" + key] for key in ("mem_addr", "mem_wmask", "mem_wdata"))
                if row["event_kind"] != 0 or row["event_insn"] == 0x30200073 or row["event_mem_kind"] == 4:
                    self.reservation = None  # Trap, MRET, or a retiring SC.
                elif row["event_mem_kind"] == 3 and row["event_mem_rmask"]:
                    self.reservation = addr
                if mask:
                    base = addr & ~3
                    if self.cfg["ram_base"] <= base < self.cfg["ram_base"] + self.cfg["ram_bytes"]:
                        for lane in range(4):
                            if mask & (1 << lane):
                                self.ram[base + lane] = (data >> (8 * lane)) & 0xFF
                        if base == self.reservation:
                            self.reservation = None
                    elif addr == self.cfg["uart_tx_addr"]:
                        self.uart.append(data & 0xFF)
                yield row

    def finish(self):
        s, last = self.summary, self.last
        require(last is not None and [s[key] for key in COUNTS] == self.counts,
                f"{self.path}: empty trace or event totals disagree with summary")
        tohost = s["test_tohost"]
        require(last["event_kind"] == 0 and (last["event_mem_addr"] & ~3) == tohost and last["event_mem_wmask"],
                f"{self.path}: terminal tohost write did not retire as the last event")
        # Untouched lanes come from the shared ELF, not the event stream.
        for lane in range(4):
            if tohost + lane in self.ram:
                require(self.ram[tohost + lane] == (s["tohost_value"] >> (8 * lane)) & 0xFF,
                        f"{self.path}: tohost summary disagrees with retired byte lane {lane}")
        decoded, pending = s["uart_decoded_bytes"], s["uart_pending"]
        require(s["uart_tx_bytes"] == self.uart and decoded == self.uart[:len(decoded)] and
                len(self.uart) == len(decoded) + int(pending) and s["uart_completed_frames"] == len(decoded) and
                s["uart_frame_errors"] == s["uart_aborted_frames"] == 0,
                f"{self.path}: UART write bytes or serial decoding disagree with the retired TX stream")
        ram_patch = hashlib.sha256()
        for addr, byte in sorted(self.ram.items()):
            ram_patch.update(addr.to_bytes(4, "little") + bytes([byte]))
        return {"outcome": s["outcome"], "tohost_address": tohost, "tohost_value": s["tohost_value"],
                "uart_tx_bytes": self.uart, "pc": last["event_pc_after"], "gprs": self.gprs,
                "trap_csrs": {key: last["event_" + key] for key in SNAPSHOTS},
                "last_explicit_csr_writes": self.csr_writes, "lr_reservation_address": self.reservation,
                "written_ram_bytes": len(self.ram), "ram_patch_sha256": ram_patch.hexdigest()}


def compare(left, right, result, expected):
    history = deque(maxlen=2)
    first_diff = first_input = None
    last_consistent = None
    for index, (m1, m2) in enumerate(zip_longest(left, right)):
        pair = {"event_index": index, "m1": m1, "m2": m2}
        if first_diff is not None:
            if index <= first_diff["event_index"] + 2:
                first_diff["context"].append(pair)
            continue
        if first_input is not None:
            continue  # Drain and validate the suffix, but the inputs are no longer aligned.
        changes = ({"length": {"m1_has_event": m1 is not None, "m2_has_event": m2 is not None}}
                   if m1 is None or m2 is None else
                   {key: {"m1": m1[key], "m2": m2[key]} for key in ARCH_FIELDS if m1[key] != m2[key]})
        if m1 is not None and m2 is not None:
            reason = timing_dependency(m1, left.cfg)
            if reason and reason == timing_dependency(m2, right.cfg):
                # Only sampled values (and their immediate writeback) are uncertain at this event.
                fields = set()
                if reason in ("uart_status", "timer") and m1["event_mem_rmask"] and m2["event_mem_rmask"]:
                    fields.update(("event_mem_rdata", "event_rd_data"))
                if reason in ("counter", "irq") and m1["event_csr_read"] and m2["event_csr_read"]:
                    fields.update(("event_csr_rdata", "event_rd_data"))
                    if (m1["event_insn"] == m2["event_insn"] and
                            (m1["event_insn"] >> 12) & 3 in (2, 3) and
                            m1["event_csr_write"] and m2["event_csr_write"]):
                        fields.add("event_csr_wdata")
                sampled = {key: changes.pop(key) for key in sorted(fields & changes.keys())}
                result["input_boundary"] = {"category": reason, "reason": EXCLUSIONS[reason],
                                             "uncertain_fields": sorted(fields), "sampled_differences": sampled,
                                             "last_consistent_event": last_consistent, **pair}
                if not changes:
                    first_input = result["first_unaligned_input"] = result["input_boundary"]
        if changes:
            first_diff = {"kind": "event_length" if "length" in changes else "event", "fields": changes,
                          "context": [*history, pair], "event_index": index}
            result["first_difference"] = first_diff
        elif first_input is None:
            last_consistent = index
        history.append(pair)
    result["last_consistent_event"] = last_consistent
    result["event_lengths"] = {"m1": left.length, "m2": right.length}
    result["retirement_lengths"] = {"m1": left.counts[0], "m2": right.counts[0]}
    m1_state, m2_state = left.finish(), right.finish()
    result["final"] = {"m1": m1_state, "m2": m2_state}
    actual = {"m1": m1_state["tohost_value"], "m2": m2_state["tohost_value"]}
    if any(value != expected for value in actual.values()):
        result["termination_error"] = f"tohost values {actual}, expected {expected} on both simulators"
    if first_diff is None and first_input is None:
        changes = {key: {"m1": value, "m2": m2_state[key]} for key, value in m1_state.items() if m2_state[key] != value}
        if changes:
            first_diff = result["first_difference"] = {"kind": "final_state", "fields": changes,
                                                      "context": list(history), "event_index": left.length}
    if first_diff:
        result.update(status="fail", error=f"first {first_diff['kind']} difference at event index {first_diff['event_index']}")
    elif "termination_error" in result:
        result.update(status="fail", error=result["termination_error"])
    elif first_input:
        result.update(status="skip", exclusions={first_input["category"]: first_input["reason"]})
    else:
        result["status"] = "pass"
    return result


def uart_boundary_controls(traces, baseline, expected):
    boundary = baseline.get("first_unaligned_input", {})
    require(baseline["status"] == "skip" and boundary.get("category") == "uart_status",
            "UART control did not reach a validated status-read boundary")
    i, row = boundary["event_index"], boundary["m2"]
    require(i > 0 and row["event_rd_write"] and row["event_mem_rmask"] == 15,
            "UART control requires a prefix and a full-word load into a register")
    with traces[1].path.open() as stream:
        before = json.loads(next(line for j, line in enumerate(stream) if j == i - 1))
    sample = boundary["m1"]["event_mem_rdata"] ^ 1
    sample_only = {"event_mem_rdata": sample, "event_rd_data": sample}
    variations = (
        ("sample-only", {i: sample_only}, expected, "skip", None),
        ("prefix-mstatus", {i - 1: {"event_mstatus": before["event_mstatus"] ^ 8}}, expected, "fail", i - 1),
        ("boundary-mstatus", {i: sample_only | {"event_mstatus": row["event_mstatus"] ^ 8}}, expected, "fail", i),
        ("wrong-tohost", {i: sample_only}, 2 if expected == 1 else 1, "fail", None),
    )
    checks = {}
    for name, mutations, tohost, status, index in variations:
        left, right = traces
        observed = compare(Trace(left.path, left.summary, 1, left.cfg),
                           Trace(right.path, right.summary, 2, right.cfg, mutations), {}, tohost)
        difference = observed.get("first_difference", {})
        require(observed["status"] == status and
                (index is None or (difference.get("event_index") == index and set(difference["fields"]) == {"event_mstatus"})) and
                (name != "wrong-tohost" or "termination_error" in observed) and
                (name != "sample-only" or observed["last_consistent_event"] == i - 1),
                f"UART boundary negative control {name} failed: {observed}")
        checks[name] = {"status": status, "mutations": mutations, "expected_tohost": tohost,
                        "difference": difference, "termination_error": observed.get("termination_error"),
                        "boundary": observed.get("first_unaligned_input")}
    return checks


def run_case(case, binaries, directory, timeout, cfg):
    result = dict(case, status="fail", runs={}, first_difference=None)
    try:
        result["elf_sha256"] = digest_file(Path(case["elf"]))
    except OSError as exc:
        return dict(result, error=str(exc))
    directory.mkdir()
    traces, errors = [], []
    for version, (side, build) in enumerate(binaries.items(), 1):
        work = directory / side
        work.mkdir()
        trace, summary = work / "trace.jsonl", work / "summary.json"
        log = work / f"{PREFIX}-{side}.log"
        command = [str(build.sim), "--elf", case["elf"], "--trace", str(trace), "--summary", str(summary), *case["args"]]
        run = result["runs"][side] = {"command": command, "log": str(log), "trace": str(trace), "summary": str(summary)}
        with log.open("xb") as stream:
            stream.write((shlex.join(command) + "\n").encode())
            stream.flush()
            try:
                invocation = provenance.Invocation(command, build)
                require(invocation.elf_sha256 == result["elf_sha256"], "ELF identity changed between runs")
                run["returncode"] = subprocess.run(command, cwd=work, env=invocation.env,
                                                    stdout=stream, stderr=subprocess.STDOUT,
                                                    timeout=timeout, check=False).returncode
                invocation.validate(run["returncode"])
                run["identity"] = invocation.evidence()
                s = read_summary(summary, run["returncode"], version, case["elf"], cfg)
                options = dict(zip(case["args"][::2], case["args"][1::2]))
                require(s["test_tohost"] == number(options.get("--tohost", cfg["test_tohost"])),
                        "summary tohost address differs from requested platform/options")
                run.update(pipeline_version=version, outcome=s["outcome"], cycles=s["cycles"],
                           bus_counts={key: s[key] for key in BUS_COUNTS if key in s},
                           uart_decoded_bytes=s["uart_decoded_bytes"], uart_pending=s["uart_pending"])
                traces.append(Trace(trace, s, version, cfg))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                message = f"{side}: {exc} (returncode={run.get('returncode')}; see {log})"
                stream.write(("\n" + message + "\n").encode())
                errors.append(message)
    if errors:
        return dict(result, error="; ".join(errors))
    try:
        compare(*traces, result, case["expect_tohost"])
        if case["name"] == "platform_uart_string_zero":
            result["uart_boundary_controls"] = uart_boundary_controls(traces, result, case["expect_tohost"])
        return result
    except (OSError, ValueError) as exc:
        return dict(result, status="fail", error=str(exc))


def self_test(directory, cfg):
    pc, tohost = cfg["reset_pc"], cfg["test_tohost"]
    base = dict.fromkeys((*EVENT_FIELDS, *BUS_TIMING), 0)
    write = dict(base, cycle=11, epoch=0, epoch_start_cycle=2, fetch_accept_cycle=4,
                 event_valid=1, event_insn_valid=1, event_insn=0x00100293,
                 event_pc_before=pc, event_pc_after=pc + 4, event_rd_write=1, event_rd_addr=5, event_rd_data=1)
    store = dict(write, cycle=25, fetch_accept_cycle=13, mem_accept_cycle=22, mem_complete_cycle=24,
                 event_order=1, event_insn=0x00532023, event_pc_before=pc + 4, event_pc_after=pc + 8,
                 event_rd_write=0, event_rd_addr=0, event_rd_data=0, event_mem_valid=1,
                 event_mem_kind=2, event_mem_addr=tohost, event_mem_wmask=15, event_mem_wdata=1)
    summary = dict(cycles=25, reset_cycles=2, retirements=2, exceptions=0, interrupts=0,
                   test_tohost=tohost, tohost_value=1, outcome="pass", uart_tx_bytes=[], uart_decoded_bytes=[],
                   uart_pending=False, uart_completed_frames=0, uart_aborted_frames=0, uart_frame_errors=0)
    original, mutated = directory / "equal.jsonl", directory / "rd-data-mutated.jsonl"
    for path, rows in ((original, [write, store]), (mutated, [dict(write, event_rd_data=2), store])):
        with path.open("x") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
    checks = {}
    for name, path in (("equal", original), ("mutated_rd_data", mutated)):
        checks[name] = compare(Trace(original, summary, 1, cfg), Trace(path, summary, 1, cfg), {}, 1)
    diff = checks["mutated_rd_data"].get("first_difference") or {}
    passed = (checks["equal"]["status"] == "pass" and checks["mutated_rd_data"]["status"] == "fail" and
              diff.get("fields") == {"event_rd_data": {"m1": 1, "m2": 2}} and diff.get("event_index") == 0)
    uart = dict(write, cycle=18, event_order=1, event_pc_before=pc + 4, event_pc_after=pc + 8,
                event_insn=0x0042a303, event_rd_addr=6, event_rd_data=0, event_mem_valid=1,
                event_mem_kind=1, event_mem_addr=cfg["uart_status_addr"], event_mem_rmask=15)
    uart_end = dict(store, event_order=2, event_pc_before=pc + 8, event_pc_after=pc + 12)
    uart_summary = dict(summary, retirements=3)

    def uart_trace(name, head, sample, version):
        fields = dict.fromkeys(BUS_FIELDS[2][len(BUS_FIELDS[1]):], 0) if version == 2 else {}
        path = directory / f"uart-{name}.jsonl"
        with path.open("x") as stream:
            for row in (head, sample, uart_end):
                stream.write(json.dumps(row | fields) + "\n")
        return Trace(path, uart_summary, version, cfg)

    samples = (
        ("sample-only", {}, {"event_mem_rdata": 1, "event_rd_data": 1}, 1, "skip", None),
        ("prefix-mstatus", {"event_mstatus": 8}, {}, 1, "fail", "event_mstatus"),
        ("boundary-mstatus", {}, {"event_mstatus": 8, "event_rd_data": 1}, 1, "fail", "event_mstatus"),
        ("wrong-tohost", {}, {"event_rd_data": 1}, 2, "fail", "termination_error"),
    )
    for name, head, sample, expected, status, field in samples:
        result = compare(uart_trace(name + "-m1", write, uart, 1),
                         uart_trace(name + "-m2", write | head, uart | sample, 2), {}, expected)
        checks[name] = result
        passed &= result["status"] == status and (field is None or field in result or
                                                   field in result.get("first_difference", {}).get("fields", {}))
    raw = dict(uart, event_mem_rmask=4, event_mem_rdata=0x5a8034d2, ex_accept_cycle=0, mem_present_cycle=0)
    try:
        validate_event(raw, write, uart_summary, 2, pc)
    except ValueError as exc:
        checks["inactive-m2-lane"] = str(exc)
        passed &= "inactive rdata lane" in str(exc)
    else:
        passed = False
    return {"mode": "self-test", "status": "pass" if passed else "fail", "checks": checks,
            "exit_status": 0 if passed else 1}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("elf", nargs="*", type=Path, help="shared deterministic ELF(s)")
    parser.add_argument("--m1", type=Path, help="pinned native M1 kv32_sim")
    parser.add_argument("--m2", type=Path, help="M2 kv32_sim")
    parser.add_argument("--manifest", type=Path, help="JSON fixture manifest (instead of positional ELFs)")
    parser.add_argument("--out-dir", type=Path, help="new, nonexistent output directory (required for simulator runs)")
    parser.add_argument("--platform", type=Path, default=ROOT / "config/platform.json", help="shared platform config")
    parser.add_argument("--expect-tohost", type=number, default=1, help="expected tohost word for positional ELFs")
    parser.add_argument("--timeout", type=float, default=60, help="wall-clock timeout per simulator in seconds")
    parser.add_argument("--self-test", action="store_true", help="check identical and mutated traces")
    parser.add_argument("--make-uart-fixtures", type=Path, help="write a new portable UART boundary replay directory")
    args = parser.parse_args()
    if args.make_uart_fixtures:
        if args.self_test or args.elf or args.manifest or args.m1 or args.m2 or args.out_dir:
            parser.error("--make-uart-fixtures does not accept comparison arguments")
        from run_tests import Code, Config, fixture, uart_fixture
        cfg = Config.load(args.platform)
        directory = args.make_uart_fixtures.resolve()
        directory.mkdir()
        code = Code(cfg.text)
        code.finish(cfg)
        cases = []
        for name, image in (("tohost-control", fixture(cfg, code)),
                            ("platform_uart_string_zero", uart_fixture(cfg, b"KV32 UART\r\n"))):
            elf = directory / (name + ".elf")
            elf.write_bytes(image.elf)
            cases.append({"name": name, "elf": elf.name, "args": ["--seed", "0", "--max-cycles", "100000",
                                                                  "--req-stall", "0", "--rsp-stall", "0"]})
        dump_json(directory / "manifest.json", {"cases": cases})
        return 0
    if args.self_test:
        if args.elf or args.manifest or args.m1 or args.m2:
            parser.error("--self-test does not accept simulators or fixtures")
    elif not (args.m1 and args.m2 and args.out_dir and bool(args.elf) != bool(args.manifest)):
        parser.error("provide --m1, --m2, --out-dir and either ELF paths or --manifest")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    try:
        cfg = {key: number(value) for key, value in load_json(args.platform).items()}
        cases = [] if args.self_test else list(cases_from(args))
        require(args.self_test or cases, "no fixture cases")
        if args.out_dir:
            directory = args.out_dir.absolute()
            directory.mkdir()  # Refuse to reuse existing evidence (including a symlink).
        else:
            directory = Path(tempfile.mkdtemp(prefix=f"{PREFIX}-self-test-"))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.self_test:
        result = self_test(directory, cfg)
        lines = [f"{result['status'].upper()}: equal trace and mutated rd_data negative control"]
    else:
        binaries = {side: path.resolve() for side, path in (("m1", args.m1), ("m2", args.m2))}
        builds, unavailable = {}, []
        for side, path in binaries.items():
            try:
                build = provenance.load_build(path, int(side[1]))
                if side == "m2":
                    require(build.manifest["inputs"]["config"] == cfg,
                            "M2 compiled platform differs from the selected configuration")
                builds[side] = build
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                unavailable.append(f"{side}: {exc}")
        results, lines = [], []
        for i, (case, exclusions) in enumerate(cases, 1):
            if exclusions:
                item = dict(case, status="skip", exclusions=exclusions)
            elif unavailable:
                item = dict(case, status="blocked", error="; ".join(unavailable))
            else:
                item = run_case(case, builds, directory / f"case-{i:04}", args.timeout, cfg)
            results.append(item)
            detail = item.get("error") or "; ".join(item.get("exclusions", {}).values())
            lines.append(f"{item['status'].upper()} {item['name']}" + (f": {detail}" if detail else ""))
        counts = Counter(item["status"] for item in results)
        exit_status = 1 if counts["fail"] else 2 if counts["blocked"] or not counts["pass"] else 0
        result = {"schema_version": 1, "mode": "comparison", "exit_status": exit_status, "cases": results,
                  "platform": str(args.platform.resolve()), "manifest": str(args.manifest.resolve()) if args.manifest else None,
                  "manifest_sha256": digest_file(args.manifest) if args.manifest else None,
                  "simulators": {side: {"path": str(path), "build": builds[side].evidence() if side in builds else None}
                                 for side, path in binaries.items()},
                  "counts": {key: counts[key] for key in ("pass", "fail", "skip", "blocked")},
                  "exclusions_by_category": dict(Counter(key for item in results for key in item.get("exclusions", {}))),
                  "comparison_scope": "all event fields and epoch; retired UART TX stream with per-run serial validation; "
                                      "cycles, bus counts and unfinished UART frame progress are diagnostic only"}
        lines.append(f"Totals: {result['counts']}; exit status {exit_status}")
    report = directory / f"{PREFIX}-results.json"
    dump_json(report, result)
    lines.append(f"Results: {report}")
    with (directory / f"{PREFIX}.log").open("x") as log:
        log.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return result["exit_status"]


if __name__ == "__main__":
    sys.exit(main())
