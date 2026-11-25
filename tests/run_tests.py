import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass


ROOT = Path(__file__).resolve().parents[1]
MASK = 0xFFFFFFFF
EVENT_FIELDS = (
    "valid kind order pc_before pc_after insn_valid insn rs1_addr rs2_addr "
    "rs1_data rs2_data rd_write rd_addr rd_data mem_valid mem_kind mem_addr "
    "mem_rmask mem_wmask mem_rdata mem_wdata csr_valid csr_addr csr_read "
    "csr_write csr_rdata csr_wdata trap_cause trap_tval mstatus mepc mcause mtval"
).split()
EVENT_KEYS = {"event_" + name for name in EVENT_FIELDS}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def signed(value, bits):
    value &= (1 << bits) - 1
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def config_number(value):
    return int(value, 0) if isinstance(value, str) else int(value)


@dataclass(frozen=True)
class Config:
    ram_base: int
    ram_bytes: int
    reset_pc: int
    mtvec_reset: int
    test_tohost: int
    clock_hz: int

    @classmethod
    def load(cls):
        source = json.loads((ROOT / "config" / "platform.json").read_text())
        cfg = cls(**{key: config_number(source[key]) for key in cls.__dataclass_fields__})
        check(cfg.reset_pc == cfg.ram_base, "fixtures require RESET_PC at RAM_BASE")
        check(cfg.mtvec_reset == cfg.ram_base + 0x100, "fixtures require trap vector at +0x100")
        check(cfg.test_tohost == cfg.ram_base + 0x1000, "fixtures require TEST_TOHOST at +0x1000")
        check(cfg.ram_bytes >= 0x2000 and cfg.ram_bytes % 4 == 0, "fixture RAM is too small/unaligned")
        check(cfg.ram_base + cfg.ram_bytes <= 1 << 32, "RAM wraps address space")
        return cfg

    @property
    def text(self):
        return self.ram_base + 0x200

    @property
    def data(self):
        return self.ram_base + 0x1800

    @property
    def bss(self):
        return self.ram_base + 0x1900

    def contains(self, address, size=4):
        return self.ram_base <= address and address + size <= self.ram_base + self.ram_bytes


def i_type(opcode, rd, funct3, rs1, immediate):
    check(-2048 <= immediate <= 2047, "I immediate out of range")
    return ((immediate & 0xFFF) << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode


def addi(rd, rs1, immediate):
    return i_type(0x13, rd, 0, rs1, immediate)


def lw(rd, rs1, immediate=0):
    return i_type(0x03, rd, 2, rs1, immediate)


def jalr(rd, rs1, immediate=0):
    return i_type(0x67, rd, 0, rs1, immediate)


def reg_op(rd, rs1, rs2, subtract=False):
    return (int(subtract) << 30) | (rs2 << 20) | (rs1 << 15) | (rd << 7) | 0x33


def sw(rs2, rs1, immediate=0):
    check(-2048 <= immediate <= 2047, "S immediate out of range")
    imm = immediate & 0xFFF
    return ((imm >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (2 << 12) | ((imm & 31) << 7) | 0x23


def branch(rs1, rs2, offset, not_equal=False):
    check(offset % 2 == 0 and -4096 <= offset <= 4094, "B immediate out of range")
    imm = offset & 0x1FFF
    return (((imm >> 12) << 31) | (((imm >> 5) & 63) << 25) | (rs2 << 20) |
            (rs1 << 15) | (int(not_equal) << 12) | (((imm >> 1) & 15) << 8) |
            (((imm >> 11) & 1) << 7) | 0x63)


def jal(rd, offset):
    check(offset % 2 == 0 and -(1 << 20) <= offset < (1 << 20), "J immediate out of range")
    imm = offset & 0x1FFFFF
    return (((imm >> 20) << 31) | (((imm >> 1) & 1023) << 21) |
            (((imm >> 11) & 1) << 20) | (((imm >> 12) & 255) << 12) | (rd << 7) | 0x6F)


class Code:
    def __init__(self, address):
        self.address = address
        self.words = []

    @property
    def pc(self):
        return self.address + 4 * len(self.words)

    def emit(self, instruction):
        pc = self.pc
        self.words.append(instruction & MASK)
        return pc

    def li(self, rd, value):
        value &= MASK
        self.emit(((((value + 0x800) >> 12) & 0xFFFFF) << 12) | (rd << 7) | 0x37)
        self.emit(addi(rd, rd, signed(value, 12)))

    def finish(self, cfg, value=1):
        self.li(30, cfg.test_tohost)
        self.emit(addi(31, 0, value))
        self.emit(sw(31, 30))
        self.emit(jal(0, 0))

    def expect(self, cfg, register, value):
        self.li(29, value)
        self.emit(branch(register, 29, cfg.mtvec_reset - self.pc, True))


@dataclass
class Fixture:
    elf: bytes
    ram: bytearray


def fixture(cfg, code, probe=None, initial=None, observe_regs=()):
    text = bytearray(0x800)
    struct.pack_into("<I", text, cfg.reset_pc - cfg.ram_base, jal(0, cfg.text - cfg.reset_pc))
    handler = Code(cfg.mtvec_reset)
    for register in observe_regs:
        # Read the physical GPR after trap entry; the trap event alone cannot
        # establish that a suppressed destination write really was suppressed.
        handler.emit(addi(26, register, 0))
    if probe is not None:
        handler.li(28, probe)
        handler.emit(lw(27, 28))
    handler.finish(cfg, 2)
    for block in (handler, code):
        offset = block.address - cfg.ram_base
        check(offset >= 0 and offset + 4 * len(block.words) <= len(text), "fixture text overflow")
        for index, instruction in enumerate(block.words):
            struct.pack_into("<I", text, offset + index * 4, instruction)
    data = bytearray(0x900)
    for address, value in (initial or {}).items():
        offset = address - cfg.test_tohost
        check(0 <= offset <= len(data) - 4 and offset % 4 == 0, "fixture data outside file-backed RAM")
        struct.pack_into("<I", data, offset, value & MASK)
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 243, 1, cfg.reset_pc, 52, 0, 0, 52, 32, 2, 0, 0, 0)
    text_offset = 0x100
    data_offset = text_offset + len(text)
    phdrs = (struct.pack("<IIIIIIII", 1, text_offset, cfg.ram_base, cfg.ram_base, len(text), len(text), 5, 4) +
             struct.pack("<IIIIIIII", 1, data_offset, cfg.test_tohost, cfg.test_tohost, len(data), 0x1000, 6, 4))
    elf = header + phdrs + bytes(text_offset - len(header) - len(phdrs)) + text + data
    ram = bytearray(cfg.ram_bytes)
    ram[:len(text)] = text
    ram[0x1000:0x1000 + len(data)] = data
    return Fixture(bytes(elf), ram)


class Trap(Exception):
    def __init__(self, cause, tval):
        self.cause = cause
        self.tval = tval & MASK


class ResetEpoch(Exception):
    pass


@dataclass
class Reference:
    events: list
    requests: list
    counts: dict
    outcome: str


def reference(cfg, image, fault=None, fault_addr=None, reset_after=None, event_limit=2000, prefix=False):
    ram = bytearray(image.ram)
    events = []
    requests = []
    counts = {key: 0 for key in (
        "retirements", "exceptions", "interrupts", "accepted_requests", "completed_responses",
        "successful_stores", "resets", "cancelled_requests", "faulted_requests", "error_responses",
        "outstanding_requests", "tohost_value")}
    registers = [0] * 32
    pc, order, epoch = cfg.reset_pc, 0, 0
    mepc = mcause = mtval = 0

    def read(address):
        return struct.unpack_from("<I", ram, address - cfg.ram_base)[0]

    def bus(kind, address, instruction_pc, value=0):
        counts["accepted_requests"] += 1
        injected = fault == kind and (fault_addr is None or fault_addr == address)
        counts["faulted_requests"] += int(injected)
        cancelled = counts["resets"] == 0 and counts["accepted_requests"] == reset_after
        requests.append({"kind": kind, "addr": address, "pc": instruction_pc, "value": value,
                         "cancelled": cancelled, "error": injected})
        if cancelled:
            counts["resets"] += 1
            counts["cancelled_requests"] += 1
            raise ResetEpoch()
        counts["completed_responses"] += 1
        counts["error_responses"] += int(injected)
        return injected

    while len(events) < event_limit:
        event = {"event_" + key: 0 for key in EVENT_FIELDS}
        event.update(epoch=epoch, event_valid=1, event_order=order, event_pc_before=pc,
                     event_mstatus=0x1800, event_mepc=mepc, event_mcause=mcause, event_mtval=mtval)
        next_pc = (pc + 4) & MASK
        rd_value = None
        tohost_store = False
        try:
            if not cfg.contains(pc):
                raise Trap(1, pc)
            if bus("fetch", pc, pc):
                raise Trap(1, pc)
            insn = read(pc)
            event.update(event_insn_valid=1, event_insn=insn)
            op, rd, f3 = insn & 127, (insn >> 7) & 31, (insn >> 12) & 7
            rs1, rs2, f7 = (insn >> 15) & 31, (insn >> 20) & 31, insn >> 25
            imm_i = signed(insn >> 20, 12)
            legal = (op in (0x37, 0x17, 0x6F) or
                     (op == 0x67 and f3 == 0) or (op == 0x63 and f3 in (0, 1)) or
                     (op == 0x13 and f3 == 0) or (op == 0x33 and f3 == 0 and f7 in (0, 32)) or
                     (op in (0x03, 0x23) and f3 == 2) or (op == 0x0F and f3 == 0) or
                     insn in (0x00000073, 0x00100073, 0x10500073))
            if not legal:
                raise Trap(2, 0)
            if op in (0x67, 0x63, 0x13, 0x33, 0x03, 0x23):
                event.update(event_rs1_addr=rs1, event_rs1_data=registers[rs1])
            if op in (0x63, 0x33, 0x23):
                event.update(event_rs2_addr=rs2, event_rs2_data=registers[rs2])
            if op == 0x37:
                rd_value = insn & 0xFFFFF000
            elif op == 0x17:
                rd_value = pc + (insn & 0xFFFFF000)
            elif op == 0x13:
                rd_value = registers[rs1] + imm_i
            elif op == 0x33:
                rd_value = registers[rs1] - registers[rs2] if f7 == 32 else registers[rs1] + registers[rs2]
            elif op in (0x63, 0x6F, 0x67):
                taken = True
                if op == 0x63:
                    immediate = (((insn >> 31) << 12) | (((insn >> 7) & 1) << 11) |
                                 (((insn >> 25) & 63) << 5) | (((insn >> 8) & 15) << 1))
                    target = (pc + signed(immediate, 13)) & MASK
                    taken = (registers[rs1] != registers[rs2]) if f3 else (registers[rs1] == registers[rs2])
                elif op == 0x6F:
                    immediate = (((insn >> 31) << 20) | (((insn >> 12) & 255) << 12) |
                                 (((insn >> 20) & 1) << 11) | (((insn >> 21) & 1023) << 1))
                    target = (pc + signed(immediate, 21)) & MASK
                else:
                    target = ((registers[rs1] + imm_i) & MASK) & ~1
                if taken:
                    if target & 3:
                        raise Trap(0, target)
                    next_pc = target
                if op != 0x63:
                    rd_value = (pc + 4) & MASK
            elif op in (0x03, 0x23):
                store = op == 0x23
                immediate = signed(((insn >> 25) << 5) | ((insn >> 7) & 31), 12) if store else imm_i
                address = (registers[rs1] + immediate) & MASK
                event.update(event_mem_valid=1, event_mem_kind=2 if store else 1, event_mem_addr=address)
                if address & 3:
                    raise Trap(6 if store else 4, address)
                if not cfg.contains(address):
                    raise Trap(7 if store else 5, address)
                if bus("store" if store else "load", address, pc, registers[rs2] if store else 0):
                    raise Trap(7 if store else 5, address)
                if store:
                    struct.pack_into("<I", ram, address - cfg.ram_base, registers[rs2])
                    counts["successful_stores"] += 1
                    event.update(event_mem_wmask=15, event_mem_wdata=registers[rs2])
                    tohost_store = address == cfg.test_tohost and read(address) != 0
                else:
                    rd_value = read(address)
                    event.update(event_mem_rmask=15, event_mem_rdata=rd_value)
            elif insn == 0x00000073:
                raise Trap(11, 0)
            elif insn == 0x00100073:
                raise Trap(3, 0)
            if rd_value is not None and rd != 0:
                registers[rd] = rd_value & MASK
                event.update(event_rd_write=1, event_rd_addr=rd, event_rd_data=registers[rd])
            counts["retirements"] += 1
        except ResetEpoch:
            registers = [0] * 32
            pc, order, epoch = cfg.reset_pc, 0, epoch + 1
            mepc = mcause = mtval = 0
            continue
        except Trap as trap:
            counts["exceptions"] += 1
            mepc, mcause, mtval = pc, trap.cause, trap.tval
            next_pc = cfg.mtvec_reset
            event.update(event_kind=1, event_trap_cause=mcause, event_trap_tval=mtval,
                         event_mepc=mepc, event_mcause=mcause, event_mtval=mtval)
        event["event_pc_after"] = next_pc
        events.append(event)
        order += 1
        pc = next_pc
        if tohost_store:
            counts["tohost_value"] = read(cfg.test_tohost)
            return Reference(events, requests, counts, "pass" if counts["tohost_value"] == 1 else "fail")
    if prefix:
        counts["tohost_value"] = read(cfg.test_tohost)
        return Reference(events, requests, counts, "timeout")
    raise AssertionError("fixture reference exceeded event budget")


def boot_fixture(cfg):
    code = Code(cfg.text)
    code.emit(addi(0, 0, 99))
    code.li(1, MASK)
    code.emit(addi(2, 1, 1))
    code.expect(cfg, 2, 0)
    code.li(3, 0x7FFFFFFF)
    code.emit(addi(3, 3, 1))
    code.expect(cfg, 3, 0x80000000)
    code.emit(reg_op(4, 3, 3))
    code.emit(reg_op(4, 4, 1, True))
    code.expect(cfg, 4, 1)
    code.emit(reg_op(4, 4, 4))
    code.expect(cfg, 4, 2)
    auipc_pc = code.emit((5 << 7) | 0x17)
    code.expect(cfg, 5, auipc_pc)
    code.emit(addi(6, 0, -2048))
    code.emit(addi(6, 6, 2047))
    code.expect(cfg, 6, MASK)
    code.li(10, cfg.data)
    code.emit(sw(3, 10))
    code.emit(lw(11, 10))
    code.expect(cfg, 11, 0x80000000)
    code.emit(lw(0, 10))
    code.emit(sw(0, 10, 4))
    code.emit(lw(11, 10, 4))
    code.expect(cfg, 11, 0)
    code.li(12, cfg.bss)
    code.emit(lw(13, 12))
    code.expect(cfg, 13, 0)
    code.emit(lw(12, 12))
    code.expect(cfg, 12, 0)
    code.emit(branch(0, 0, 8))
    code.emit(0)
    code.emit(branch(4, 0, 8, True))
    code.emit(0)
    code.emit(branch(4, 0, 2))
    code.emit(branch(4, 4, 2, True))
    link_pc = code.emit(jal(14, 8))
    code.emit(0)
    code.expect(cfg, 14, link_pc + 4)
    target = code.pc + 16
    code.li(15, target | 1)
    overlap_pc = code.emit(jalr(15, 15))
    code.emit(0)
    code.expect(cfg, 15, overlap_pc + 4)
    code.emit(addi(16, 0, 3))
    loop = code.pc
    code.emit(addi(16, 16, -1))
    code.emit(branch(16, 0, loop - code.pc, True))
    for fm in range(16):
        code.emit((fm << 28) | (((fm * 17) & 255) << 20) | (4 << 15) | (3 << 7) | 0x0F)
    code.emit(0x8330000F)
    code.emit(0x0100000F)
    code.emit(0x10500073)
    code.expect(cfg, 0, 0)
    code.li(30, cfg.test_tohost)
    code.emit(sw(0, 30))
    code.emit(lw(17, 30))
    code.expect(cfg, 17, 0)
    code.finish(cfg)
    return fixture(cfg, code)


def single_fixture(cfg, instruction, setup=None, probe=None, initial=None, observe_regs=()):
    code = Code(cfg.text)
    if setup is not None:
        setup(code)
    pc = code.emit(instruction)
    code.finish(cfg)
    return fixture(cfg, code, probe, initial, observe_regs), pc


def compare_events(actual, expected):
    check(len(actual) == len(expected), f"event count {len(actual)} != {len(expected)}")
    for index, (observed, wanted) in enumerate(zip(actual, expected)):
        target = dict(wanted)
        if wanted["event_kind"] == 1 and not wanted["event_insn_valid"]:
            descriptor = observed["event_mem_valid"]
            check(descriptor in (0, 1), "invalid fetch-fault memory descriptor")
            target["event_mem_valid"] = descriptor
            target["event_mem_addr"] = wanted["event_pc_before"] if descriptor else 0
        for key, value in target.items():
            check(observed[key] == value,
                  f"event {index} pc={wanted['event_pc_before']:#010x} {key}: {observed[key]} != {value}")


def read_trace(path, cycles):
    events = []
    last_cycle = 0
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        item = json.loads(line)
        check(set(item) == EVENT_KEYS | {"cycle", "epoch"}, f"trace field set at line {line_number}")
        for key, value in item.items():
            check(type(value) is int and value >= 0, f"nonnumeric/negative trace field {key}")
            bits = 64 if key in ("cycle", "epoch", "event_order") else 32
            check(value < 1 << bits, f"trace field overflow {key}")
        for key in ("valid", "insn_valid", "rd_write", "mem_valid", "csr_valid", "csr_read", "csr_write"):
            check(item["event_" + key] <= 1, f"invalid trace flag {key}")
        for key in ("rs1_addr", "rs2_addr", "rd_addr"):
            check(item["event_" + key] < 32, f"invalid register field {key}")
        check(item["event_mem_kind"] < 8 and item["event_csr_addr"] < 4096, "invalid trace selector")
        check(item["event_mem_rmask"] < 16 and item["event_mem_wmask"] < 16, "invalid memory masks")
        check(item["event_valid"] == 1 and item["event_kind"] in (0, 1, 2), "invalid event")
        check(last_cycle < item["cycle"] <= cycles, "trace cycles are not strictly increasing/in summary span")
        last_cycle = item.pop("cycle")
        events.append(item)
    return events


class Runner:
    def __init__(self, sim, build_dir, cfg, timeout):
        self.sim = sim
        self.cfg = cfg
        self.timeout = timeout
        self.run_dir = Path(tempfile.mkdtemp(prefix="checkpoint-a-", dir=build_dir))
        self.results = []
        self.traces = {}
        self.summaries = {}

    def invoke(self, name, elf_bytes, options):
        directory = self.run_dir / name
        directory.mkdir()
        elf = directory / "program.elf"
        elf.write_bytes(elf_bytes)
        trace = directory / "trace.jsonl"
        summary = directory / "summary.json"
        command = [str(self.sim), "--elf", str(elf), "--trace", str(trace), "--summary", str(summary)] + options
        result = {"name": name, "status": "fail", "command": command, "directory": str(directory)}
        self.results.append(result)
        start = time.monotonic()
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout, check=False)
            (directory / "stdout.txt").write_text(completed.stdout)
            (directory / "stderr.txt").write_text(completed.stderr)
            result["returncode"] = completed.returncode
            check(completed.returncode >= 0, f"simulator terminated by signal {-completed.returncode}")
            check(summary.is_file(), "missing simulator summary (assertion/crash or CLI failure)")
            report = json.loads(summary.read_text())
            result["summary"] = report
            check(report.get("schema_version") == 1, "unsupported summary schema")
            check(report.get("exit_status") == completed.returncode, "summary/exit status mismatch")
            check(report.get("clock_hz") == self.cfg.clock_hz, "generated CLOCK_HZ differs from config")
            check(report.get("test_tohost") == self.cfg.test_tohost, "generated TEST_TOHOST differs from config")
            for key in ("cycles", "retirements", "exceptions", "interrupts", "accepted_requests",
                        "completed_responses", "successful_stores", "resets", "cancelled_requests",
                        "faulted_requests", "error_responses", "outstanding_requests", "tohost_value",
                        "req_stall_cycles", "rsp_stall_cycles", "stallcycles", "seed"):
                check(type(report.get(key)) is int and report[key] >= 0, "missing/invalid summary field " + key)
            check(report["outstanding_requests"] in (0, 1), "more than one outstanding request")
            check(report["accepted_requests"] == report["completed_responses"] + report["cancelled_requests"] +
                  report["outstanding_requests"], "summary bus conservation failed")
            check(report["stallcycles"] == report["req_stall_cycles"] + report["rsp_stall_cycles"],
                  "stall cycles double counted")
            check(report["stallcycles"] <= report["cycles"], "impossible stall cycle total")
            events = read_trace(trace, report["cycles"])
            check(report["retirements"] == sum(e["event_kind"] == 0 for e in events), "retirement accounting")
            check(report["exceptions"] == sum(e["event_kind"] == 1 for e in events), "exception accounting")
            check(report["interrupts"] == 0, "unexpected checkpoint-A interrupt")
            self.traces[name], self.summaries[name] = events, report
            result["architectural_trace_sha256"] = hashlib.sha256(
                json.dumps(events, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            return result, report, events
        except subprocess.TimeoutExpired as error:
            for stream, content in (("stdout", error.stdout), ("stderr", error.stderr)):
                if isinstance(content, bytes):
                    content = content.decode(errors="replace")
                (directory / (stream + ".txt")).write_text(content or "")
            result["error"] = "external simulator process timed out"
        except (AssertionError, OSError, ValueError, KeyError) as error:
            result["error"] = str(error)
        finally:
            result["elapsed_seconds"] = round(time.monotonic() - start, 6)
        return result, None, None

    def case(self, name, image, seed=1, req=0, rsp=0, fault=None, fault_addr=None, reset_after=None,
             expected_outcome="pass", trap=None, same_as=None):
        options = ["--seed", str(seed), "--max-cycles", "100000", "--req-stall", str(req), "--rsp-stall", str(rsp)]
        if fault is not None:
            options += ["--fault", fault]
        if fault_addr is not None:
            options += ["--fault-addr", hex(fault_addr)]
        if reset_after is not None:
            options += ["--reset-after-request", str(reset_after)]
        result, report, events = self.invoke(name, image.elf, options)
        if report is None:
            return
        try:
            expected = reference(self.cfg, image, fault, fault_addr, reset_after)
            check(expected.outcome == expected_outcome, "fixture oracle outcome differs from named expectation")
            check(report["outcome"] == expected_outcome, f"unexpected simulator outcome {report['outcome']}")
            check(result["returncode"] == (0 if expected_outcome == "pass" else 1), "unexpected exit status")
            check(report["seed"] == seed and report["req_stall"] == req and report["rsp_stall"] == rsp,
                  "simulator changed requested stall settings/seed")
            check(report["fault"] == fault and report["fault_addr"] == fault_addr and
                  report["reset_after_request"] == reset_after, "simulator changed fault/reset options")
            compare_events(events, expected.events)
            for key, value in expected.counts.items():
                check(report[key] == value, f"summary {key}: {report[key]} != {value}")
            last = events[-1]
            check(last["event_kind"] == 0 and last["event_mem_kind"] == 2 and last["event_mem_wmask"] == 15 and
                  last["event_mem_addr"] == self.cfg.test_tohost and last["event_mem_wdata"] == report["tohost_value"],
                  "simulator stopped before tohost store retired")
            if trap is not None:
                fault_pc, cause, tval = trap
                exceptions = [event for event in events if event["event_kind"] == 1]
                check(len(exceptions) == 1, "expected exactly one exception")
                event = exceptions[0]
                check((event["event_pc_before"], event["event_trap_cause"], event["event_trap_tval"]) ==
                      (fault_pc, cause, tval), "wrong exception PC/cause/tval")
                check(not any(e["event_kind"] == 0 and e["event_pc_before"] == fault_pc for e in events),
                      "faulting instruction retired")
                check(event["event_rd_write"] == event["event_mem_rmask"] == event["event_mem_wmask"] == 0,
                      "fault has architectural effects")
            if same_as is not None:
                check(same_as in self.traces, "missing baseline trace")
                check(events == self.traces[same_as], "seed/stalls changed an architectural event field")
                check(report["cycles"] > self.summaries[same_as]["cycles"], "requested stalls did not delay execution")
            result["status"] = "pass"
        except (AssertionError, KeyError, ValueError) as error:
            result["error"] = str(error)

    def reject(self, name, data):
        result, report, events = self.invoke("elf_" + name, data, ["--max-cycles", "1000"])
        if report is None:
            return
        try:
            check(result["returncode"] == 2 and report["outcome"] == "error", "malformed ELF was not rejected")
            check(report["cycles"] == report["accepted_requests"] == 0 and not events,
                  "malformed ELF reached execution")
            check(bool(report["message"]), "ELF rejection has no diagnostic")
            result["status"] = "pass"
        except (AssertionError, KeyError) as error:
            result["error"] = str(error)

    def watchdog(self, image):
        result, report, events = self.invoke("watchdog", image.elf, ["--max-cycles", "100", "--seed", "0"])
        if report is None:
            return
        try:
            check(result["returncode"] == 3 and report["outcome"] == "timeout", "watchdog did not fail")
            check(report["cycles"] == 100 and report["tohost_value"] == 0 and report["exceptions"] == 0,
                  "watchdog changed architectural outcome")
            check(bool(events), "watchdog did not save completed trace events")
            expected = reference(self.cfg, image, event_limit=len(events), prefix=True)
            compare_events(events, expected.events)
            result["status"] = "pass"
        except (AssertionError, KeyError) as error:
            result["error"] = str(error)

    def invalid_cli(self, image):
        elf = self.run_dir / "cli-valid.elf"
        elf.write_bytes(image.elf)
        protected = self.run_dir / "protected-output.txt"
        marker = b"existing output must remain unchanged\n"
        with protected.open("xb") as output:
            output.write(marker)
        cases = {
            "missing_elf": [], "unknown": ["--unknown", "1"], "negative_seed": ["--seed", "-1"],
            "overflow_seed": ["--seed", str(1 << 64)], "malformed_integer": ["--seed", "0xzz"],
            "zero_watchdog": ["--max-cycles", "0"], "overflow_stall": ["--req-stall", str(1 << 32)],
            "zero_reset": ["--reset-after-request", "0"], "invalid_fault": ["--fault", "amo"],
            "address_without_fault": ["--fault-addr", "0x80000000"],
            "duplicate": ["--seed", "1", "--seed", "2"], "missing_value": ["--seed"],
            "output_aliases_elf": ["--trace", str(elf)],
            "existing_trace": ["--trace", str(protected)],
            "existing_summary": ["--summary", str(protected)],
        }
        for name, options in cases.items():
            command = [str(self.sim)] + ([] if name == "missing_elf" else ["--elf", str(elf)]) + options
            result = {"name": "cli_" + name, "status": "fail", "command": command}
            self.results.append(result)
            try:
                completed = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout, check=False)
                result.update(returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr)
                check(completed.returncode == 2, "invalid CLI did not fail with status 2")
                report = json.loads(completed.stdout)
                check(report["outcome"] == "error" and report["cycles"] == 0 and bool(report["message"]),
                      "invalid CLI reached execution or lacked diagnostics")
                check(elf.read_bytes() == image.elf, "CLI validation modified input ELF")
                check(protected.read_bytes() == marker, "simulator overwrote an existing output")
                result["status"] = "pass"
            except (AssertionError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                result["error"] = str(error)


def malformed_images(valid, cfg):
    def changed(offset, value, fmt="I"):
        data = bytearray(valid)
        struct.pack_into("<" + fmt, data, offset, value)
        return bytes(data)

    cases = {
        "oversized": valid + bytes(16 * 1024 * 1024 + 1 - len(valid)),
        "truncated_header": valid[:20], "bad_magic": b"BAD!" + valid[4:],
        "elf64": changed(4, 2, "B"), "big_endian": changed(5, 2, "B"),
        "ident_version": changed(6, 2, "B"), "wrong_type": changed(16, 3, "H"),
        "wrong_machine": changed(18, 62, "H"), "wrong_version": changed(20, 2),
        "wrong_entry": changed(24, cfg.reset_pc + 4), "compressed_flag": changed(36, 1),
        "float_abi": changed(36, 4), "rve_flag": changed(36, 8), "unknown_flags": changed(36, 0x80000000),
        "header_size": changed(40, 51, "H"), "ph_entry_size": changed(42, 31, "H"),
        "no_phdrs": changed(44, 0, "H"), "extended_phnum": changed(44, 0xFFFF, "H"),
        "ph_table_overflow": changed(28, 0xFFFFFFF0), "ph_table_in_header": changed(28, 16),
        "truncated_phdrs": valid[:100], "filesz_gt_memsz": changed(52 + 16, 0x801),
        "file_span_overflow": changed(52 + 4, 0xFFFFFFF0), "different_vaddr": changed(52 + 8, cfg.ram_base + 4),
        "mem_span_overflow": changed(52 + 20, MASK), "bad_segment_align": changed(52 + 28, 3),
        "bad_segment_congruence": changed(52 + 4, 0x102), "bad_segment_flags": changed(52 + 24, 0x80),
        "entry_not_executable": changed(52 + 24, 6), "entry_in_bss": changed(52 + 16, 0),
        "dynamic_segment": changed(52, 2), "interpreter_segment": changed(52, 3),
        "bad_section_table": changed(32, 0xFFFFFFF0), "missing_section_table": changed(48, 1, "H"),
        "missing_string_table": changed(50, 1, "H"),
    }
    for name, address, memory_size in (("segment_below_ram", cfg.ram_base - 4, 0x800),
                                       ("segment_past_ram", cfg.ram_base + cfg.ram_bytes, 0x800),
                                       ("segment_wrap", 0xFFFFFF00, 0x800)):
        data = bytearray(valid)
        struct.pack_into("<II", data, 52 + 8, address, address)
        struct.pack_into("<I", data, 52 + 20, memory_size)
        cases[name] = bytes(data)
    data = bytearray(valid)
    struct.pack_into("<II", data, 84 + 8, cfg.ram_base + 0x400, cfg.ram_base + 0x400)
    cases["overlapping_loads"] = bytes(data)
    return cases


def run_suite(runner, cfg):
    boot = boot_fixture(cfg)
    runner.case("boot_zero_stalls", boot, seed=0)
    for seed, req, rsp in ((1, 3, 5), (7, 11, 13), (42, 31, 31), (MASK, 0, 17),
                           (0xFFFFFFFFFFFFFFFF, 19, 0), (0, 127, 127)):
        runner.case(f"boot_seed_{seed}_req_{req}_rsp_{rsp}", boot, seed, req, rsp, same_as="boot_zero_stalls")
    runner.case("boot_seed_42_repeat", boot, seed=42, req=31, rsp=31, same_as="boot_zero_stalls")
    repeat = runner.results[-1]
    if repeat["status"] == "pass":
        baseline = "boot_seed_42_req_31_rsp_31"
        if (runner.traces.get(baseline) != runner.traces["boot_seed_42_repeat"] or
                runner.summaries.get(baseline, {}).get("cycles") != runner.summaries["boot_seed_42_repeat"]["cycles"]):
            repeat.update(status="fail", error="same seed/options did not reproduce trace and cycle count")
    for kind, instruction, cause in (("fetch", addi(2, 0, 5), 1), ("load", lw(2, 1), 5), ("store", sw(2, 1), 7)):
        def setup(code):
            code.li(1, cfg.data)
            code.li(2, 0xAABBCCDD)
        image, pc = single_fixture(cfg, instruction, setup, cfg.data if kind == "store" else None,
                                   {cfg.data: 0x13579BDF}, observe_regs=(2,))
        address = pc if kind == "fetch" else cfg.data
        for stalled in (False, True):
            runner.case(f"fault_{kind}_{'stalled' if stalled else 'zero'}", image, seed=91,
                        req=9 if stalled else 0, rsp=17 if stalled else 0, fault=kind, fault_addr=address,
                        expected_outcome="fail", trap=(pc, cause, address))
        runner.case(f"fault_{kind}_address_miss", image, fault=kind, fault_addr=address + 1)
    for kind, address in (("fetch", cfg.data), ("load", cfg.text), ("store", cfg.text)):
        runner.case("fault_kind_isolation_" + kind, boot, fault=kind, fault_addr=address)
    image, pc = single_fixture(cfg, lw(2, 1), lambda code: code.li(1, cfg.data))
    runner.case("fault_load_all_addresses", image, fault="load", expected_outcome="fail", trap=(pc, 5, cfg.data))
    code = Code(cfg.text)
    code.finish(cfg, 7)
    runner.case("explicit_tohost_failure", fixture(cfg, code), expected_outcome="fail")
    illegal = {
        "fence_i": 0x0000100F, "mret": 0x30200073, "mul": 0x020000B3,
        "op_near_funct7": 0x420000B3, "op_near_funct3": 0x000010B3,
        "addi_near_funct3": 0x00001093, "shift_bit25": 0x02001013,
        "jalr_near_funct3": 0x000010E7, "ecall_nonzero_rd": 0x000000F3,
        "ecall_nonzero_rs1": 0x00008073, "ebreak_nonzero_rs1": 0x00108073,
        "wfi_nonzero_rd": 0x105000F3, "unsupported_branch": 0x00004063,
        "unsupported_lb_x0": 0x00000003, "unsupported_sb": 0x00000023,
        "lr": 0x100020AF, "malformed_lr": 0x101020AF, "sc": 0x180020AF,
        "amoadd": 0x000020AF, "compressed_word": 0x00000001,
        "long_encoding": 0x0000001F, "zero_word": 0, "all_ones": MASK,
    }
    for funct3 in (1, 2, 3, 5, 6, 7):
        illegal["csr_funct3_" + str(funct3)] = 0x30000073 | (funct3 << 12) | (1 << 7)
    illegal["csr_discard_read"] = 0x30001073
    for name, instruction in illegal.items():
        image, pc = single_fixture(cfg, instruction)
        runner.case("illegal_" + name, image, req=2, rsp=3, seed=5, expected_outcome="fail", trap=(pc, 2, 0))
    for name, instruction, cause in (("ecall", 0x00000073, 11), ("ebreak", 0x00100073, 3)):
        image, pc = single_fixture(cfg, instruction)
        runner.case(name, image, expected_outcome="fail", trap=(pc, cause, 0))
    for not_equal in (False, True):
        for taken in (False, True):
            code = Code(cfg.text)
            code.emit(addi(1, 0, int(taken == not_equal)))
            pc = code.emit(branch(0, 1, 2, not_equal))
            code.finish(cfg)
            runner.case(f"{'bne' if not_equal else 'beq'}_{'taken' if taken else 'untaken'}_pc_plus_2",
                        fixture(cfg, code), expected_outcome="fail" if taken else "pass",
                        trap=(pc, 0, pc + 2) if taken else None)
    image, pc = single_fixture(cfg, jal(5, 2), lambda code: code.li(5, 0x12345678), observe_regs=(5,))
    runner.case("jal_misaligned_no_link", image, expected_outcome="fail", trap=(pc, 0, pc + 2))
    for low in (0, 1, 2, 3):
        code = Code(cfg.text)
        target = cfg.text + 16
        code.li(5, target + low)
        pc = code.emit(jalr(5, 5))
        code.emit(0)
        code.expect(cfg, 5, pc + 4)
        code.finish(cfg)
        runner.case(f"jalr_overlap_low_{low}", fixture(cfg, code, observe_regs=(5,)),
                    expected_outcome="fail" if low & 2 else "pass",
                    trap=(pc, 0, target + 2) if low & 2 else None)
    outside = (cfg.ram_base + cfg.ram_bytes) & MASK
    code = Code(cfg.text)
    code.li(1, outside)
    code.emit(jalr(5, 1))
    runner.case("aligned_jump_then_fetch_fault", fixture(cfg, code), expected_outcome="fail", trap=(outside, 1, outside))
    for store in (False, True):
        instruction = sw(2, 1) if store else lw(2, 1)
        for name, address, cause in (("misaligned_ram", cfg.data + 2, 6 if store else 4),
                                     ("misaligned_unmapped", MASK, 6 if store else 4),
                                     ("outside_ram", outside, 7 if store else 5),
                                     ("uart_omitted", 0x10000000, 7 if store else 5),
                                     ("timer_omitted", 0x02000000, 7 if store else 5),
                                     ("top_of_address_space", 0xFFFFFFFC, 7 if store else 5)):
            image, pc = single_fixture(cfg, instruction, lambda code, addr=address: code.li(1, addr))
            runner.case(f"{'store' if store else 'load'}_{name}", image, expected_outcome="fail", trap=(pc, cause, address))
    image, pc = single_fixture(cfg, lw(0, 1), lambda code: code.li(1, outside))
    runner.case("load_x0_still_faults", image, expected_outcome="fail", trap=(pc, 5, outside))
    code = Code(cfg.text)
    code.li(1, cfg.ram_base + cfg.ram_bytes - 4)
    code.li(2, 0x89ABCDEF)
    code.emit(sw(2, 1))
    code.emit(lw(3, 1))
    code.expect(cfg, 3, 0x89ABCDEF)
    code.finish(cfg)
    runner.case("last_ram_word", fixture(cfg, code), req=4, rsp=8)
    runner.case("reset_first_fetch", boot, seed=21, req=3, rsp=7, reset_after=1)
    code = Code(cfg.text)
    code.emit(addi(20, 20, 0))  # Observe zero before reinitializing after reset.
    code.emit(addi(20, 0, 99))  # Be nonzero when the later request is cancelled.
    code.li(1, cfg.data)
    code.emit(lw(6, 1, 4))
    code.emit(lw(2, 1))
    code.emit(addi(2, 2, 1))
    code.emit(sw(2, 1))
    code.emit(addi(3, 0, 77))
    code.emit(sw(3, 1, 4))
    code.emit(lw(4, 1))
    code.emit(lw(5, 1, 4))
    code.finish(cfg)
    image = fixture(cfg, code)
    ordinary = reference(cfg, image)
    nth = next(index + 1 for index, request in enumerate(ordinary.requests)
               if request["kind"] == "store" and request["addr"] == cfg.data + 4)
    for req, rsp in ((0, 0), (11, 23)):
        runner.case(f"reset_pending_store_req_{req}_rsp_{rsp}", image, seed=48, req=req, rsp=rsp, reset_after=nth)
    code = Code(cfg.text)
    code.emit(jal(0, 0))
    runner.watchdog(fixture(cfg, code))
    for name, data in malformed_images(boot.elf, cfg).items():
        runner.reject(name, data)
    runner.invalid_cli(boot)


def main():
    parser = argparse.ArgumentParser(description="Checkpoint-A directed instruction-encoder fixtures; no compiler or assembler is invoked")
    parser.add_argument("--sim", required=True, type=Path)
    parser.add_argument("--build-dir", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=30.0, help="external process timeout in seconds per case")
    args = parser.parse_args()
    sim = args.sim.expanduser().resolve()
    build_dir = args.build_dir.expanduser().resolve()
    if not sim.is_file() or not os.access(sim, os.X_OK):
        parser.error("--sim must name an existing executable; this runner never builds it")
    if build_dir == ROOT or ROOT in build_dir.parents:
        parser.error("--build-dir must be outside the source tree")
    if not (0 < args.timeout < float("inf")):
        parser.error("--timeout must be finite and positive")
    build_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config.load()
    runner = Runner(sim, build_dir, cfg, args.timeout)
    fatal = None
    try:
        run_suite(runner, cfg)
    except Exception as error:
        fatal = f"{type(error).__name__}: {error}"
        runner.results.append({"name": "fixture_runner", "status": "fail", "error": fatal})
    failed = sum(item["status"] != "pass" for item in runner.results)
    status = int(failed != 0 or fatal is not None)
    results = {
        "schema_version": 1, "suite": "kv32-checkpoint-a", "fixture_version": 1,
        "generator": "small RV32 instruction encoder, not compiled firmware or a full assembler",
        "config": cfg.__dict__, "sim": str(sim), "sim_sha256": hashlib.sha256(sim.read_bytes()).hexdigest(),
        "python": sys.version, "host": platform.platform(), "run_directory": str(runner.run_dir),
        "limitations": ["Only the checkpoint-A instruction whitelist; CSR/MRET/atomics are negative cases",
                        "RAM only; no peripherals, interrupts, differential ISA model, or full architectural suite",
                        "Simulator/compiler versions and assertion-enabled build must be supplied by the external build",
                        "Fetch faults permit either no memory descriptor or a FETCH descriptor at the fault PC"],
        "cases": runner.results, "passed": len(runner.results) - failed, "failed": failed, "exit_status": status,
    }
    text = json.dumps(results, indent=2, sort_keys=True) + "\n"
    # Keep reports in this exclusively created run directory. Never follow or
    # replace a pre-existing fixed-name report in the caller's BUILD_DIR.
    report_path = runner.run_dir / "results.json"
    with report_path.open("x") as report:
        report.write(text)
    print(json.dumps({"results": str(report_path), "run_directory": str(runner.run_dir),
                      "cases": [{"name": item["name"], "status": item["status"], "error": item.get("error")}
                                for item in runner.results],
                      "passed": results["passed"], "failed": failed, "exit_status": status}, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
