#!/usr/bin/env python3
"""Gate G: compare KV32 M1/M2 architectural events, not simulator timing.

Pass ELF paths directly, or use --manifest with e.g.:
  {"cases": [{"name": "alu", "elf": "alu.elf", "args": ["--seed", "7"]},
             {"elf": "trap.elf", "expect_tohost": 2},
             {"elf": "timer.elf", "skip_reason": "mtime read is not boundary-aligned"}]}
Paths in a manifest are relative to the manifest. The default expected tohost
word is 1; set a nonzero alternative for a deliberately failing guest.
The runner builds the fixed M1 Git revision in the new output directory;
--m2 selects the current M2 build. Declare unsupported external stimuli in the
manifest, especially if a fixture can hang without them. A skipped case or a
compared prefix ending in differing time samples is not a comparison pass.
"""

import argparse
from collections import Counter, deque
import hashlib
from itertools import zip_longest
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

import kv32_provenance as provenance
from run_tests import decompress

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
    "counter": "mcycle samples differ because the elapsed clocks are not aligned",
    "timer": "live mtime samples differ on an unaligned time base",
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
    reported = summary.get("pipeline_version", 1 if version == 1 else None)
    require(type(reported) is int and reported == version, f"expected pipeline version {version}, got {reported}")
    require(summary.get("elf") == elf, "summary ELF differs from the input image")
    require(all(uint(summary.get(key), 32) and summary[key] == cfg[key] for key in ("clock_hz", "uart_div")),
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
    require(kind != 0 or row["event_trap_cause"] == row["event_trap_tval"] == 0, "retirement carries trap payload")
    for group, flag, fields in (("CSR", "csr_valid", "csr_addr csr_read csr_write csr_rdata csr_wdata"),
                                 ("memory", "mem_valid", "mem_kind mem_addr mem_rmask mem_wmask mem_rdata mem_wdata"),
                                 ("CSR read", "csr_read", "csr_rdata"), ("CSR write", "csr_write", "csr_wdata"),
                                 ("memory read", "mem_rmask", "mem_rdata"), ("memory write", "mem_wmask", "mem_wdata")):
        require(row["event_" + flag] or all(row["event_" + key] == 0 for key in fields.split()), f"inactive {group} payload")
    if version == 2:
        for mode in ("r", "w"):
            mask = lane_word_mask(row[f"event_mem_{mode}mask"])
            require(row[f"event_mem_{mode}data"] & ~mask == 0, f"M2 raw trace has nonzero inactive {mode}data lane")


MASK32, MASK64 = (1 << 32) - 1, (1 << 64) - 1
COUNTER_CSRS = {0xB00: (0, 0), 0xB80: (0, 32), 0xB02: (1, 0), 0xB82: (1, 32)}
INHIBIT, MIP = 0x320, 0x344
MODELED_CSRS = {*COUNTER_CSRS, INHIBIT, MIP}


def check_rd(row, rd, value, source):
    expected = (int(rd != 0), rd, value if rd else 0)
    actual = tuple(row["event_" + key] for key in ("rd_write", "rd_addr", "rd_data"))
    require(actual == expected, f"{source} writeback: expected {expected}, got {actual}")


def mmio_sample(row, insn, gprs, cfg):
    """Validate STATUS/mtime accesses before classifying live samples."""
    rs1, rd = (insn >> 15) & 31, (insn >> 7) & 31
    op = insn & 0x7f
    imm = ((insn >> 25) << 5 | rd) if op == 0x23 else insn >> 20
    imm -= 4096 if insn >> 31 else 0
    decoded_address = (gprs[rs1] + imm) & MASK32 if op in (3, 0x23) else None
    addresses = {cfg["uart_status_addr"]: "uart_status", cfg["mtime_addr"]: "timer", cfg["mtime_addr"] + 4: "timer"}
    traced_address = row["event_mem_addr"] if row["event_mem_valid"] else None
    category = addresses.get(decoded_address) or addresses.get(traced_address)
    if not category:
        return None
    source = "UART STATUS" if category == "uart_status" else "mtime"
    if category == "timer" and insn & 0x707f == 0x2023:
        rs2 = (insn >> 20) & 31
        require(decoded_address == traced_address and row["event_mem_kind"] == 2 and
                row["event_mem_wmask"] == 15 and not row["event_mem_rmask"],
                "mtime retirement must be an aligned SW at its decoded address")
        require((row["event_rs1_addr"], row["event_rs1_data"], row["event_rs2_addr"], row["event_rs2_data"],
                 row["event_mem_wdata"]) == (rs1, gprs[rs1], rs2, gprs[rs2], gprs[rs2]), "mtime SW operands/data")
        check_rd(row, 0, 0, "mtime SW")
        return None
    require(insn & 0x707f == 0x2003 and decoded_address == traced_address and
            row["event_mem_kind"] == 1 and row["event_mem_rmask"] == 15 and not row["event_mem_wmask"],
            f"{source} retirement must be an aligned LW at its decoded address")
    require((row["event_rs1_addr"], row["event_rs1_data"]) == (rs1, gprs[rs1]), f"{source} LW base operand")
    value = row["event_mem_rdata"]
    require(category != "uart_status" or value in (0, 1), "UART STATUS reserved bits must be zero")
    check_rd(row, rd, value, source)
    return category, "event_mem_rdata", {"event_rd_data"} if rd else set()


class CounterOracle:
    """Pre-edge CSR values from reset, elapsed edges and retired CSR encodings.

    Trace CSR/readback payloads are assertions, never inputs to the counters.
    mcycle halves are timing-dependent until explicitly re-seeded while held.
    minstret is determined by retirement, including across traps and stalls.
    """

    def __init__(self, reset_end):
        self.previous_cycle = reset_end
        self.inhibit = 0
        self.counters = [0, 0]
        self.cycle_seeded = {0, 32}

    def step(self, row, insn, gprs):
        old_inhibit = self.inhibit
        gap = row["cycle"] - self.previous_cycle - 1
        self.previous_cycle = row["cycle"]
        if not old_inhibit & 1 and gap:
            self.counters[0] = (self.counters[0] + gap) & MASK64
            self.cycle_seeded.clear()

        retired = row["event_kind"] == 0
        addr, funct3 = insn >> 20, (insn >> 12) & 7
        decoded = insn & 0x7f == 0x73 and funct3 in (1, 2, 3, 5, 6, 7) and addr in MODELED_CSRS
        traced = row["event_csr_valid"] and row["event_csr_addr"] in MODELED_CSRS
        sample, written_counter = None, None
        if retired and (decoded or traced):
            rd, rs1, operation = (insn >> 7) & 31, (insn >> 15) & 31, funct3 & 3
            read, write = operation != 1 or rd != 0, operation == 1 or rs1 != 0
            label = f"CSR 0x{addr:03x}"
            require(decoded and row["event_csr_valid"] and row["event_csr_addr"] == addr and
                    row["event_csr_read"] == read and row["event_csr_write"] == write, f"{label} trace intents/address")
            source = rs1 if funct3 & 4 else gprs[rs1]
            operands = (0, 0) if funct3 & 4 else (rs1, source)
            require((row["event_rs1_addr"], row["event_rs1_data"]) == operands, f"{label} source operand")
            counter, shift = COUNTER_CSRS.get(addr, (None, 0))
            if counter is not None:
                old = (self.counters[counter] >> shift) & MASK32
            elif addr == INHIBIT:
                old = old_inhibit
            else:
                # The platform supplies live mip. Writes are accepted but
                # ignored, and report the unchanged pending-bit snapshot.
                old = row["event_csr_rdata" if read else "event_csr_wdata"]
                require(old & ~0x888 == 0, "mip reserved bits must be zero")
            if read:
                require(row["event_csr_rdata"] == old,
                        f"{label} pre-edge sample: expected 0x{old:08x}, got 0x{row['event_csr_rdata']:08x}")
            check_rd(row, rd, old, label)
            dependent_write = write and (addr == MIP or operation != 1)
            if read and (addr == MIP or (counter == 0 and shift not in self.cycle_seeded)):
                fields = ({"event_rd_data"} if rd else set()) | ({"event_csr_wdata"} if dependent_write else set())
                sample = ("irq" if addr == MIP else "counter", "event_csr_rdata", fields)
            elif addr == MIP and write:
                sample = ("irq", "event_csr_wdata", set())
            if write:
                value = source if operation == 1 else old | source if operation == 2 else old & ~source
                if addr == INHIBIT:
                    value &= 5
                elif addr == MIP:
                    value = old
                require(row["event_csr_wdata"] == value,
                        f"{label} effective write: expected 0x{value:08x}, got 0x{row['event_csr_wdata']:08x}")
                if addr == INHIBIT:
                    self.inhibit = value
                elif counter is not None:
                    written_counter = counter
                    self.counters[counter] = (self.counters[counter] & ~(MASK32 << shift)) | (value << shift)
                    if counter == 0 and (operation == 1 or shift in self.cycle_seeded):
                        self.cycle_seeded.add(shift)

        if written_counter != 0 and not old_inhibit & 1:
            self.counters[0] = (self.counters[0] + 1) & MASK64
            self.cycle_seeded.clear()
        if written_counter != 1 and retired and not old_inhibit & 4:
            self.counters[1] = (self.counters[1] + 1) & MASK64
        return sample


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
        self.counter_oracle = CounterOracle(summary["reset_cycles"])
        self.sample = None

    def __iter__(self):
        with self.path.open() as stream:
            for lineno, line in enumerate(stream, 1):
                try:
                    row = json.loads(line, object_pairs_hook=unique_object)
                    row.update(self.mutations.get(lineno - 1, {}))
                    validate_event(row, self.last, self.summary, self.version, self.cfg["reset_pc"])
                    if self.version == 1:
                        for mode in ("r", "w"):
                            row[f"event_mem_{mode}data"] &= lane_word_mask(row[f"event_mem_{mode}mask"])
                    raw = row["event_insn"]
                    insn = raw if raw & 3 == 3 else decompress(raw & 0xffff)
                    self.sample = self.counter_oracle.step(row, insn, self.gprs)
                    if row["event_kind"] == 0:
                        memory_sample = mmio_sample(row, insn, self.gprs, self.cfg)
                        require(not (self.sample and memory_sample), "CSR and MMIO samples in the same retirement")
                        self.sample = self.sample or memory_sample
                except ValueError as exc:
                    raise ValueError(f"{self.path}:{lineno}: {exc}") from exc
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
        if (m1 is not None and m2 is not None and left.sample and right.sample and
                left.sample[:2] == right.sample[:2] and
                not changes.keys() & {"epoch", "event_order", "event_pc_before", "event_kind", "event_insn", "event_insn_valid"}):
            reason, sampled_field, dependent_fields = left.sample
            # A shared event sampling the same value is an ordinary comparison.
            # Only an actual input difference permits excluding its validated effects.
            if sampled_field in changes:
                fields = {sampled_field} | (dependent_fields & right.sample[2])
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
        result.update(status="partial", exclusions={first_input["category"]: first_input["reason"]})
    else:
        result["status"] = "pass"
    return result


class FixedM1Build(provenance.Build):
    def __init__(self, sim, record):
        super().__init__(sim, 1, None)
        self.record = dict(record, pipeline_version=1, sim_sha256=self.sha256)

    def evidence(self):
        return self.record


def build_fixed_m1(directory, cfg, verilator, cxx):
    """Create and consume the executable in one operation; accept no external M1 binary."""
    directory.mkdir()
    source = directory / "source"
    source.mkdir()
    archive, log = directory / "source.tar", directory / "build.log"
    build = source / "build" / "fixed"
    pin = provenance.M1_REVISION
    tree = provenance.git(ROOT, "rev-parse", "--verify", pin + "^{tree}").decode().strip()
    sim = build / "obj" / "kv32_sim"
    require(not sim.exists(), "fixed M1 build output is not fresh")
    commands = [
        ["git", "-C", str(ROOT), "archive", "--format=tar", f"--output={archive}", pin],
        ["tar", "-xf", str(archive), "-C", str(source)],
        ["make", "-C", str(source), "build", f"BUILD_DIR={build}", f"VERILATOR={verilator}",
         f"CXX={cxx}", f"PYTHON={sys.executable}", f"PLATFORM_CONFIG={source / 'config/platform.json'}"],
    ]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    for option in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "GNUMAKEFLAGS", "MAKEFILES"):
        env.pop(option, None)
    with log.open("xb") as output:
        for argv in commands:
            output.write((shlex.join(argv) + "\n").encode())
            output.flush()
            subprocess.run(argv, env=env, stdout=output, stderr=subprocess.STDOUT, check=True)
    generated = build / "generated"
    require(load_json(generated / "platform.json") == cfg,
            "fixed M1 compiled platform differs from the selected configuration")
    require(os.access(sim, os.X_OK), "fixed M1 build did not produce an executable")
    return FixedM1Build(sim, {"mode": "fresh build from fixed Git archive", "revision": pin, "git_tree": tree,
                             "archive": {"path": str(archive), "sha256": digest_file(archive)},
                             "log": {"path": str(log), "sha256": digest_file(log)}, "commands": commands,
                             "tools": load_json(build / "tool_versions.json"), "config": cfg,
                             "build_environment": {key: env[key] for key in (
                                 "AR", "CC", "CFLAGS", "CPPFLAGS", "CXXFLAGS", "LDFLAGS", "OBJCACHE",
                                 "SYSTEMC_HOME", "VERILATOR_ROOT") if key in env},
                             "generated": {name: digest_file(generated / name) for name in provenance.GENERATED}})


def run_case(case, binaries, directory, timeout, cfg):
    result = dict(case, status="fail", runs={}, first_difference=None)
    try:
        result["elf_sha256"] = digest_file(Path(case["elf"]))
    except OSError as exc:
        return dict(result, error=str(exc))
    directory.mkdir()
    traces, errors = [], []
    for side, build in binaries.items():
        version = build.pipeline_version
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
        return compare(*traces, result, case["expect_tohost"])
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
    def trace(name, rows, version, mutations=None, stretch=0):
        fields = {k: 0 for k in BUS_FIELDS[2] if k not in BUS_FIELDS[1]} if version == 2 else {}
        path = directory / f"{name}-m{version}.jsonl"
        with path.open("x") as stream:
            for i, row in enumerate(rows):
                stream.write(json.dumps(row | fields | {"cycle": row["cycle"] + stretch * (i + 1)}) + "\n")
        totals = dict(summary, retirements=len(rows), cycles=rows[-1]["cycle"] + stretch * len(rows))
        return Trace(path, totals, version, cfg, mutations)

    def control(name, rows, *, m1=None, m2=None, expected=1, status="pass", difference=None,
                boundary=None, reject=None, stretch=0):
        nonlocal passed
        result = {}
        try:
            compare(trace(name, rows, 1, m1), trace(name, rows, 2, m2, stretch), result, expected)
        except ValueError as exc:
            result.update(status="fail", error=str(exc))
        diff = result.get("first_difference", {})
        input_boundary = result.get("first_unaligned_input", {})
        okay = result["status"] == status
        okay &= ((diff.get("event_index"), set(diff.get("fields", {}))) == difference
                 if difference else not diff)
        okay &= ((input_boundary.get("event_index"), input_boundary.get("last_consistent_event")) == boundary
                 if boundary else not input_boundary)
        okay &= (reject in result.get("error", "") if reject else (expected == 1 or "termination_error" in result))
        checks[name] = {"control_passed": okay, **result}
        passed &= okay

    uart_address = cfg["uart_status_addr"]
    uart_base = uart_address & ~0xfff
    uart_offset = uart_address - uart_base
    if uart_offset >= 0x800:
        uart_offset -= 0x1000
        uart_base = (uart_base + 0x1000) & MASK32
    uart_head = dict(write, event_insn=uart_base | 0x2b7, event_rd_data=uart_base)
    uart = dict(write, cycle=18, event_order=1, event_pc_before=pc + 4, event_pc_after=pc + 8,
                event_insn=(uart_offset & 0xfff) << 20 | 0x2a303, event_rs1_addr=5, event_rs1_data=uart_base,
                event_rd_addr=6, event_rd_data=0, event_mem_valid=1, event_mem_kind=1,
                event_mem_addr=uart_address, event_mem_rmask=15)
    uart_end = dict(store, event_order=2, event_pc_before=pc + 8, event_pc_after=pc + 12)
    uart_rows = [uart_head, uart, uart_end]
    busy_ready = {"event_mem_rdata": 1, "event_rd_data": 1}
    found_mstatus = {"event_mstatus"}
    control("uart-equal", uart_rows)
    control("uart-equal-then-mismatch", uart_rows, m2={2: {"event_mstatus": 8}}, status="fail", difference=(2, found_mstatus))
    control("uart-sample-only", uart_rows, m2={1: busy_ready}, status="partial", boundary=(1, 0))
    control("uart-prefix-mstatus", uart_rows, m2={0: {"event_mstatus": 8}, 1: busy_ready}, status="fail",
            difference=(0, found_mstatus))
    control("uart-boundary-mstatus", uart_rows, m2={1: busy_ready | {"event_mstatus": 8}}, status="fail",
            difference=(1, found_mstatus))
    control("uart-wrong-tohost", uart_rows, m2={1: busy_ready}, expected=2, status="fail", boundary=(1, 0))
    for side in ("m1", "m2"):
        control(f"uart-writeback-{side}", uart_rows, status="fail", reject="UART STATUS writeback",
                **{side: {1: {"event_rd_data": 1}}})
        control(f"uart-reserved-{side}", uart_rows, status="fail", reject="UART STATUS reserved bits",
                **{side: {1: {"event_mem_rdata": 2, "event_rd_data": 2}}})
    control("uart-address", uart_rows, m2={1: {"event_mem_addr": uart_address + 4}}, status="fail",
            reject="UART STATUS retirement must be an aligned LW at its decoded address")

    timer = cfg["mtime_addr"]
    timer_base = (timer + 0x800) & ~0xfff
    imm = (timer - timer_base) & 0xfff
    timer_head = dict(uart_head, event_insn=timer_base | 0x2b7, event_rd_data=timer_base)
    timer_store = dict(uart, event_insn=((imm >> 5) << 25) | 0x2a023 | ((imm & 31) << 7),
                       event_rs1_data=timer_base, event_rd_addr=0, event_rd_write=0,
                       event_mem_kind=2, event_mem_addr=timer, event_mem_wmask=15, event_mem_rmask=0)
    timer_rows = [timer_head, timer_store, uart_end]
    control("timer-write-is-not-a-sample", timer_rows)
    control("timer-write-wrong-data", timer_rows, status="fail", reject="mtime SW operands/data",
            m2={1: {"event_mem_wdata": 1}})
    control("timer-write-wrong-address", timer_rows, status="fail", m2={1: {"event_mem_addr": timer + 4}},
            reject="mtime retirement must be an aligned SW at its decoded address")

    def csr(addr, operation, rd, source, *, before=None, after=None):
        index = len(counter_rows)
        counter_rows.append(dict(base, cycle=10 + 4 * index, epoch=0, epoch_start_cycle=2,
                                 event_valid=1, event_insn_valid=1, event_order=index,
                                 event_pc_before=pc + 4 * index, event_pc_after=pc + 4 * (index + 1),
                                 event_insn=addr << 20 | source << 15 | operation << 12 | rd << 7 | 0x73,
                                 event_csr_valid=1, event_csr_addr=addr, event_csr_read=int(before is not None),
                                 event_csr_rdata=before or 0, event_csr_write=int(after is not None),
                                 event_csr_wdata=after or 0, event_rd_write=int(bool(rd)), event_rd_addr=rd,
                                 event_rd_data=(before or 0) if rd else 0))

    counter_rows = []
    csr(INHIBIT, 5, 0, 5, after=5)
    csr(0xB80, 5, 0, 3, after=3)
    csr(0xB00, 5, 0, 7, after=7)
    csr(0xB00, 7, 6, 2, before=7, after=5)  # Read before the clear, not after it.
    csr(0xB00, 2, 6, 0, before=5)
    csr(0xB80, 2, 6, 0, before=3)
    csr(0xB82, 5, 0, 3, after=3)
    csr(0xB02, 5, 0, 7, after=7)
    csr(INHIBIT, 5, 3, 0, before=5, after=0)
    csr(0xB02, 2, 6, 0, before=7)  # Clearing IR did not increment on the write edge.
    csr(INHIBIT, 5, 0, 4, after=4)
    csr(0xB02, 2, 6, 0, before=9)  # Setting IR still increments using the old IR.
    csr(0xB82, 2, 6, 0, before=3)
    n = len(counter_rows)
    counter_rows.append(dict(store, cycle=10 + 4 * n, event_order=n,
                             event_pc_before=pc + 4 * n, event_pc_after=pc + 4 * (n + 1)))
    control("counter-frozen", counter_rows, stretch=3)
    for index, addr in ((3, 0xB00), (5, 0xB80), (9, 0xB02), (12, 0xB82)):
        wrong = counter_rows[index]["event_csr_rdata"] ^ 1
        mutation = {index: {"event_csr_rdata": wrong, "event_rd_data": wrong}}
        control(f"counter-{addr:03x}-both-sides-wrong", counter_rows, m1=mutation, m2=mutation, status="fail",
                reject=f"CSR 0x{addr:03x} pre-edge sample", stretch=3)
    control("counter-wrong-effective-write", counter_rows, m2={3: {"event_csr_wdata": 7}}, status="fail",
            reject="CSR 0xb00 effective write", stretch=3)
    control("counter-wrong-inhibit-write", counter_rows, m2={0: {"event_csr_wdata": 4}}, status="fail",
            reject="CSR 0x320 effective write", stretch=3)
    raw = dict(uart, event_mem_rmask=4, event_mem_rdata=0x5a8034d2, ex_accept_cycle=0, mem_present_cycle=0)
    uart_summary = dict(summary, retirements=3)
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
    parser.add_argument("--m1", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--m2", type=Path, help="M2 kv32_sim from make build")
    parser.add_argument("--verilator", default=os.environ.get("VERILATOR", "verilator"), help="fixed M1 build tool")
    parser.add_argument("--cxx", default=os.environ.get("CXX", "clang++"), help="fixed M1 build C++ compiler")
    parser.add_argument("--manifest", type=Path, help="JSON fixture manifest (instead of positional ELFs)")
    parser.add_argument("--out-dir", type=Path, help="new, nonexistent output directory (required for simulator runs)")
    parser.add_argument("--platform", type=Path, default=ROOT / "config/platform.json", help="shared platform config")
    parser.add_argument("--expect-tohost", type=number, default=1, help="expected tohost word for positional ELFs")
    parser.add_argument("--timeout", type=float, default=60, help="wall-clock timeout per simulator in seconds")
    parser.add_argument("--self-test", action="store_true", help="check identical and mutated traces")
    parser.add_argument("--make-uart-fixtures", type=Path, help="write a new portable UART and frozen-counter replay directory")
    args = parser.parse_args()
    if args.m1:
        parser.error("--m1 no longer accepts prebuilt binaries; omit it to build the fixed M1 Git object")
    if args.make_uart_fixtures:
        if args.self_test or args.elf or args.manifest or args.m2 or args.out_dir:
            parser.error("--make-uart-fixtures does not accept comparison arguments")
        from run_tests import Code, Config, counter_frozen_fixture, fixture, uart_fixture
        cfg = Config.load(args.platform)
        directory = args.make_uart_fixtures.resolve()
        directory.mkdir()
        code = Code(cfg.text)
        code.finish(cfg)
        cases = []
        for name, image in (("tohost-control", fixture(cfg, code)),
                            ("platform_uart_string_zero", uart_fixture(cfg, b"KV32 UART\r\n")),
                            ("csr_counter_frozen", counter_frozen_fixture(cfg))):
            elf = directory / (name + ".elf")
            elf.write_bytes(image.elf)
            cases.append({"name": name, "elf": elf.name, "args": ["--seed", "0", "--max-cycles", "100000",
                                                                  "--req-stall", "0", "--rsp-stall", "0"]})
        dump_json(directory / "manifest.json", {"cases": cases, "fixture_sources": {
            path.name: digest_file(path) for path in (Path(__file__), ROOT / "tests/run_tests.py")}})
        return 0
    if args.self_test:
        if args.elf or args.manifest or args.m2:
            parser.error("--self-test does not accept simulators or fixtures")
    elif not (args.m2 and args.out_dir and bool(args.elf) != bool(args.manifest)):
        parser.error("provide --m2, --out-dir and either ELF paths or --manifest")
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
        lines = [f"{result['status'].upper()}: M1/M2 comparator controls"]
    else:
        m2_path = args.m2.resolve()
        builds, unavailable = {}, []
        if any(not exclusions for _, exclusions in cases):
            try:
                builds["m1"] = build_fixed_m1(directory / "m1-fixed", cfg, args.verilator, args.cxx)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                unavailable.append(f"m1: {exc} (see {directory / 'm1-fixed' / 'build.log'})")
            try:
                build = provenance.load_build(m2_path, 2)
                require(build.manifest["inputs"]["config"] == cfg,
                        "M2 compiled platform differs from the selected configuration")
                builds["m2"] = build
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                unavailable.append(f"m2: {exc}")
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
        checker_sources = (Path(__file__), ROOT / "tests/run_tests.py", Path(provenance.__file__))
        result = {"schema_version": 2, "mode": "comparison", "exit_status": exit_status, "cases": results,
                  "platform": str(args.platform.resolve()), "platform_sha256": digest_file(args.platform),
                  "manifest": str(args.manifest.resolve()) if args.manifest else None,
                  "manifest_sha256": digest_file(args.manifest) if args.manifest else None,
                  "comparator": {"command": [sys.executable, *sys.argv],
                                 "sources": {path.name: digest_file(path) for path in checker_sources}},
                  "simulators": {"m1": {"path": str(builds["m1"].sim) if "m1" in builds else None,
                                        "build": builds["m1"].evidence() if "m1" in builds else None},
                                 "m2": {"path": str(m2_path), "build": builds["m2"].evidence() if "m2" in builds else None}},
                  "counts": {key: counts[key] for key in ("pass", "fail", "partial", "skip", "blocked")},
                  "exclusions_by_category": dict(Counter(key for item in results for key in item.get("exclusions", {}))),
                  "comparison_scope": "all event fields and epoch through the aligned prefix; both runs independently "
                                      "validate tohost and UART TX/serial consistency; cycles used by the mcycle oracle, "
                                      "not compared across simulators"}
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
