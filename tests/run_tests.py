import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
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
TEXT_BYTES = 0x800
RANDOM_SEEDS = (0, 0x32, 0xC0FFEE)
OP_REG = {
    "ADD": (0, 0), "SUB": (0, 0x20), "SLL": (1, 0), "SLT": (2, 0),
    "SLTU": (3, 0), "XOR": (4, 0), "SRL": (5, 0), "SRA": (5, 0x20),
    "OR": (6, 0), "AND": (7, 0),
}
OP_IMM = {
    "ADDI": (0, None), "SLTI": (2, None), "SLTIU": (3, None), "XORI": (4, None),
    "ORI": (6, None), "ANDI": (7, None), "SLLI": (1, 0), "SRLI": (5, 0), "SRAI": (5, 0x20),
}
BRANCHES = {"BEQ": 0, "BNE": 1, "BLT": 4, "BGE": 5, "BLTU": 6, "BGEU": 7}
LOADS = {"LB": (0, 1, True), "LH": (1, 2, True), "LW": (2, 4, False),
         "LBU": (4, 1, False), "LHU": (5, 2, False)}
STORES = {"SB": (0, 1), "SH": (1, 2), "SW": (2, 4)}
# 覆盖门槛独立于编码器和oracle表，删除操作不得使40条RV32I要求自动缩小。
REQUIRED_RV32I = tuple(sorted("""
    LUI AUIPC JAL JALR BEQ BNE BLT BGE BLTU BGEU
    LB LH LW LBU LHU SB SH SW
    ADDI SLTI SLTIU XORI ORI ANDI SLLI SRLI SRAI
    ADD SUB SLL SLT SLTU XOR SRL SRA OR AND FENCE ECALL EBREAK
""".split()))
if len(REQUIRED_RV32I) != 40 or set(REQUIRED_RV32I) != (
        {"LUI", "AUIPC", "JAL", "JALR", "FENCE", "ECALL", "EBREAK"} |
        OP_REG.keys() | OP_IMM.keys() | BRANCHES.keys() | LOADS.keys() | STORES.keys()):
    raise AssertionError("encoding tables must match the independent 40-instruction RV32I requirement")
REQUIRED_CSR = ("CSRRW", "CSRRS", "CSRRC", "CSRRWI", "CSRRSI", "CSRRCI", "MRET")
CSR_OPS = {"CSRRW": 1, "CSRRS": 2, "CSRRC": 3, "CSRRWI": 5, "CSRRSI": 6, "CSRRCI": 7}
if len(REQUIRED_CSR) != 7 or set(REQUIRED_CSR) != CSR_OPS.keys() | {"MRET"}:
    raise AssertionError("encoding tables must match the independent six-Zicsr-plus-MRET requirement")
CSR_ZERO = frozenset((*range(0xB03, 0xB20), *range(0xB83, 0xBA0), *range(0x323, 0x340),
                      0x310, 0x344, *range(0xF11, 0xF16)))
CSR_COUNTERS = {0xB00: (0xB00, 0), 0xB80: (0xB00, 1), 0xB02: (0xB02, 0), 0xB82: (0xB02, 1)}
CSR_ADDRESSES = frozenset((0x300, 0x301, 0x304, 0x305, 0x320, 0x340, 0x341, 0x342, 0x343)) | CSR_ZERO | CSR_COUNTERS.keys()
TIMING_KEYS = {"cycle", "epoch", "epoch_start_cycle"}
BOUNDARIES = (0, 1, 0x7FFFFFFF, 0x80000000, MASK)


def csr_instruction(name, rd, address, source=0):
    check(name in CSR_OPS and 0 <= address < 4096 and 0 <= rd < 32 and 0 <= source < 32,
          "invalid CSR encoding operand")
    return (address << 20) | (source << 15) | (CSR_OPS[name] << 12) | (rd << 7) | 0x73


def csr_normalize(address, candidate):
    candidate &= MASK
    if address in CSR_ZERO:
        return 0
    if address == 0x301:
        return 0x40000100
    if address == 0x300:
        return 0x1800 | (candidate & 0x88)
    if address == 0x304:
        return candidate & 0x888
    if address in (0x305, 0x341):
        return candidate & ~3
    if address == 0x320:
        return candidate & 5
    if address == 0x342:
        interrupt, code = candidate & 0x80000000, candidate & 0x7FFFFFFF
        allowed = (3, 7, 11) if interrupt else (0, 1, 2, 3, 4, 5, 6, 7, 11)
        return interrupt | (code if code in allowed else 3 if interrupt else 0)
    return candidate


def validate_timings(timings):
    previous = None
    for index, timing in enumerate(timings):
        check(set(timing) == TIMING_KEYS, f"timing field set at event {index}")
        check(all(type(value) is int and 0 <= value < 1 << 64 for value in timing.values()),
              "invalid unsigned timing metadata")
        cycle, epoch, start = (timing[key] for key in ("cycle", "epoch", "epoch_start_cycle"))
        check(2 <= start < cycle and (start == 2 if epoch == 0 else start > 2),
              "epoch_start_cycle must identify the last reset rising edge (initially 2)")
        if previous is None:
            check(epoch in (0, 1), "first trace epoch is not reachable by the one-reset bench")
        else:
            check(cycle > previous["cycle"], "timing cycles must strictly increase")
            if epoch == previous["epoch"]:
                check(start == previous["epoch_start_cycle"], "epoch_start_cycle changed within an epoch")
            else:
                check(epoch == previous["epoch"] + 1 and start > previous["cycle"],
                      "reset epoch/start did not advance past the preceding event")
        previous = timing


class CSRBank:
    def __init__(self, cfg, checks):
        self.values = {address: 0 for address in CSR_ADDRESSES}
        self.values.update({0x300: 0x1800, 0x301: 0x40000100, 0x305: cfg.mtvec_reset})
        self.counters = {0xB00: [0, 0], 0xB02: [0, 0]}
        self.previous_cycle = None
        self.edge_inhibit = 0
        self.written = set()
        self.checks = checks

    def increment(self, address, amount):
        low, high = self.counters[address]
        if amount is None or low is None:
            # 无bench时间的预计算保留未知值，不能拿RTL读数补全或假装已验证。
            self.counters[address] = [None, None]
        else:
            total = low + amount
            self.counters[address] = [total & MASK, None if high is None else (high + (total >> 32)) & MASK]

    def begin(self, timing, epoch):
        self.edge_inhibit = self.values[0x320]
        self.written.clear()
        if timing is not None:
            check(timing["epoch"] == epoch, "bench timing epoch differs from reference reset epoch")
            previous = self.previous_cycle if self.previous_cycle is not None else timing["epoch_start_cycle"]
            # 前一event/reset的post状态到本event的pre状态，不包含当前edge。
            gap = timing["cycle"] - previous - 1
            check(gap >= 0, "counter timing precedes previous event/reset edge")
            self.previous_cycle = timing["cycle"]
            self.checks["timed_events"] += 1
        else:
            gap = None
        if not self.edge_inhibit & 1:
            self.increment(0xB00, gap)

    def read(self, address):
        if address in CSR_COUNTERS:
            counter, half = CSR_COUNTERS[address]
            value = self.counters[counter][half]
            check(value is not None, "live mcycle read/RMW requires bench cycle/epoch_start_cycle; no sampled RTL values allowed")
            self.checks["mcycle_reads" if counter == 0xB00 else "minstret_reads"] += 1
            return value
        return self.values[address]

    def write(self, address, candidate):
        value = csr_normalize(address, candidate)
        if address in CSR_COUNTERS:
            counter, half = CSR_COUNTERS[address]
            self.counters[counter][half] = value
            self.written.add(counter)
            self.checks["counter_writes"] += 1
        else:
            self.values[address] = value
        return value

    def finish(self, retired):
        if 0xB00 not in self.written and not self.edge_inhibit & 1:
            self.increment(0xB00, 1)
        if retired and 0xB02 not in self.written and not self.edge_inhibit & 4:
            self.increment(0xB02, 1)

    def snapshot(self):
        return {"event_" + name: self.values[address] for name, address in
                (("mstatus", 0x300), ("mepc", 0x341), ("mcause", 0x342), ("mtval", 0x343))}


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


def alu_register(name, rd, rs1, rs2):
    funct3, funct7 = OP_REG[name]
    return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | 0x33


def alu_immediate(name, rd, rs1, immediate):
    funct3, funct7 = OP_IMM[name]
    if funct7 is not None:
        check(0 <= immediate < 32, "RV32 shift amount out of range")
        immediate |= funct7 << 5
    return i_type(0x13, rd, funct3, rs1, immediate)


def load(name, rd, rs1, immediate=0):
    return i_type(0x03, rd, LOADS[name][0], rs1, immediate)


def store(name, rs2, rs1, immediate=0):
    check(-2048 <= immediate <= 2047, "S immediate out of range")
    imm = immediate & 0xFFF
    return ((imm >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (STORES[name][0] << 12) | ((imm & 31) << 7) | 0x23


def sw(rs2, rs1, immediate=0):
    return store("SW", rs2, rs1, immediate)


def branch(rs1, rs2, offset, not_equal=False, name=None):
    check(offset % 2 == 0 and -4096 <= offset <= 4094, "B immediate out of range")
    imm = offset & 0x1FFF
    funct3 = BRANCHES[name] if name is not None else int(not_equal)
    return (((imm >> 12) << 31) | (((imm >> 5) & 63) << 25) | (rs2 << 20) |
            (rs1 << 15) | (funct3 << 12) | (((imm >> 1) & 15) << 8) |
            (((imm >> 11) & 1) << 7) | 0x63)


def jal(rd, offset):
    check(offset % 2 == 0 and -(1 << 20) <= offset < (1 << 20), "J immediate out of range")
    imm = offset & 0x1FFFFF
    return (((imm >> 20) << 31) | (((imm >> 1) & 1023) << 21) |
            (((imm >> 11) & 1) << 20) | (((imm >> 12) & 255) << 12) | (rd << 7) | 0x6F)


def mnemonic(insn):
    opcode, funct3, funct7 = insn & 127, (insn >> 12) & 7, insn >> 25
    fixed = {0x00000073: "ECALL", 0x00100073: "EBREAK", 0x10500073: "WFI", 0x30200073: "MRET"}
    if opcode == 0x73:
        return fixed.get(insn) or next((name for name, f3 in CSR_OPS.items() if f3 == funct3), None)
    if opcode in (0x37, 0x17, 0x6F):
        return {0x37: "LUI", 0x17: "AUIPC", 0x6F: "JAL"}[opcode]
    if opcode == 0x67 and funct3 == 0:
        return "JALR"
    if opcode == 0x0F and funct3 == 0:
        return "FENCE"
    if opcode == 0x33:
        return next((name for name, selectors in OP_REG.items() if selectors == (funct3, funct7)), None)
    if opcode == 0x13:
        return next((name for name, (f3, f7) in OP_IMM.items()
                     if f3 == funct3 and (f7 is None or f7 == funct7)), None)
    if opcode == 0x63:
        return next((name for name, f3 in BRANCHES.items() if f3 == funct3), None)
    if opcode in (0x03, 0x23):
        table = LOADS if opcode == 0x03 else STORES
        return next((name for name, selectors in table.items() if selectors[0] == funct3), None)
    return None


def alu_value(name, left, right):
    left, right = left & MASK, right & MASK
    if name in ("ADD", "ADDI"):
        value = left + right
    elif name == "SUB":
        value = left - right
    elif name in ("SLT", "SLTI"):
        value = int(signed(left, 32) < signed(right, 32))
    elif name in ("SLTU", "SLTIU"):
        value = int(left < right)
    elif name in ("XOR", "XORI"):
        value = left ^ right
    elif name in ("OR", "ORI"):
        value = left | right
    elif name in ("AND", "ANDI"):
        value = left & right
    elif name in ("SLL", "SLLI"):
        value = left << (right & 31)
    elif name in ("SRL", "SRLI"):
        value = left >> (right & 31)
    elif name in ("SRA", "SRAI"):
        value = signed(left, 32) >> (right & 31)
    else:
        raise AssertionError("unknown ALU operation " + name)
    return value & MASK


def branch_taken(name, left, right):
    if name in ("BLT", "BGE"):
        left, right = signed(left, 32), signed(right, 32)
    return {"BEQ": left == right, "BNE": left != right, "BLT": left < right,
            "BGE": left >= right, "BLTU": left < right, "BGEU": left >= right}[name]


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


def fixture(cfg, code, probe=None, initial=None, observe_regs=(), handler=None, extra_blocks=()):
    text = bytearray(TEXT_BYTES)
    struct.pack_into("<I", text, cfg.reset_pc - cfg.ram_base, jal(0, cfg.text - cfg.reset_pc))
    if handler is None:
        handler = Code(cfg.mtvec_reset)
        for register in observe_regs:
            handler.emit(addi(26, register, 0))
        if probe is not None:
            handler.li(28, probe)
            handler.emit(lw(27, 28))
        handler.finish(cfg, 2)
    else:
        check(probe is None and not observe_regs, "custom handler must implement its own observations")
    check(code.address == cfg.text, "fixture main text must start at configured text address")
    check(cfg.ram_base + len(text) <= cfg.test_tohost, "fixture text/tohost overlap")
    spans = [(cfg.reset_pc, cfg.reset_pc + 4)]
    for block in (handler, code, *extra_blocks):
        offset = block.address - cfg.ram_base
        check(block.address % 4 == 0 and offset >= 0 and block.pc <= cfg.ram_base + len(text),
              "fixture text overflow/unaligned block")
        check(all(block.pc <= start or block.address >= end for start, end in spans),
              "fixture reset/handler/text/extra block overlap")
        spans.append((block.address, block.pc))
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
    counter_checks: dict


def reference(cfg, image, fault=None, fault_addr=None, reset_after=None, event_limit=2000, prefix=False, timings=None):
    ram = bytearray(image.ram)
    events = []
    requests = []
    counts = {key: 0 for key in (
        "retirements", "exceptions", "interrupts", "accepted_requests", "completed_responses",
        "successful_stores", "resets", "cancelled_requests", "faulted_requests", "error_responses",
        "outstanding_requests", "tohost_value")}
    registers = [0] * 32
    pc, order, epoch = cfg.reset_pc, 0, 0
    counter_checks = {key: 0 for key in ("timed_events", "mcycle_reads", "minstret_reads", "counter_writes")}
    bank = CSRBank(cfg, counter_checks)
    if timings is not None:
        validate_timings(timings)

    def result(outcome):
        if timings is not None:
            check(len(events) == len(timings), "reference event count differs from bench timing count")
        return Reference(events, requests, counts, outcome, counter_checks)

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
        event.update(epoch=epoch, event_valid=1, event_order=order, event_pc_before=pc)
        next_pc = (pc + 4) & MASK
        rd_value = None
        tohost_store = False
        prepared = False

        def prepare_edge():
            nonlocal prepared
            if not prepared:
                check(timings is None or len(events) < len(timings), "missing bench timing for reference event")
                bank.begin(None if timings is None else timings[len(events)], epoch)
                prepared = True

        try:
            if not cfg.contains(pc):
                raise Trap(1, pc)
            if bus("fetch", pc, pc):
                raise Trap(1, pc)
            insn = read(pc)
            event.update(event_insn_valid=1, event_insn=insn)
            op, rd = insn & 127, (insn >> 7) & 31
            rs1, rs2 = (insn >> 15) & 31, (insn >> 20) & 31
            imm_i = signed(insn >> 20, 12)
            name = mnemonic(insn)
            if name is None:
                raise Trap(2, 0)
            if name in CSR_OPS:
                address = insn >> 20
                funct3 = (insn >> 12) & 7
                read_intent = name not in ("CSRRW", "CSRRWI") or rd != 0
                write_intent = name in ("CSRRW", "CSRRWI") or rs1 != 0
                # 与译码阶段一致：先锁存 GPR 源；访问不合法时仍保留源 trace，
                # 但绝不读取/写入 CSR bank，也不产生显式 CSR 或目的寄存器效果。
                source = rs1 if funct3 & 4 else registers[rs1]
                if not funct3 & 4:
                    event.update(event_rs1_addr=rs1, event_rs1_data=source)
                if address not in CSR_ADDRESSES or (address >> 10 == 3 and write_intent):
                    raise Trap(2, 0)
                prepare_edge()
                old = bank.read(address) if read_intent else 0
                event.update(event_csr_valid=1, event_csr_addr=address, event_csr_read=int(read_intent),
                             event_csr_rdata=old, event_csr_write=int(write_intent))
                if write_intent:
                    candidate = source if funct3 & 3 == 1 else old | source if funct3 & 3 == 2 else old & ~source
                    event["event_csr_wdata"] = bank.write(address, candidate)
                if read_intent:
                    rd_value = old
            if op in (0x67, 0x63, 0x13, 0x33, 0x03, 0x23):
                event.update(event_rs1_addr=rs1, event_rs1_data=registers[rs1])
            if op in (0x63, 0x33, 0x23):
                event.update(event_rs2_addr=rs2, event_rs2_data=registers[rs2])
            if op == 0x37:
                rd_value = insn & 0xFFFFF000
            elif op == 0x17:
                rd_value = pc + (insn & 0xFFFFF000)
            elif op in (0x13, 0x33):
                operand = imm_i if op == 0x13 else registers[rs2]
                rd_value = alu_value(name, registers[rs1], operand)
            elif op in (0x63, 0x6F, 0x67):
                taken = True
                if op == 0x63:
                    immediate = (((insn >> 31) << 12) | (((insn >> 7) & 1) << 11) |
                                 (((insn >> 25) & 63) << 5) | (((insn >> 8) & 15) << 1))
                    target = (pc + signed(immediate, 13)) & MASK
                    taken = branch_taken(name, registers[rs1], registers[rs2])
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
                width = STORES[name][1] if store else LOADS[name][1]
                lane = address & 3
                lane_mask = ((1 << width) - 1) << lane
                write_data = (registers[rs2] << (8 * lane)) & MASK if store else 0
                event.update(event_mem_valid=1, event_mem_kind=2 if store else 1, event_mem_addr=address)
                if address % width:
                    raise Trap(6 if store else 4, address)
                if not cfg.contains(address, width):
                    raise Trap(7 if store else 5, address)
                if bus("store" if store else "load", address, pc, write_data):
                    raise Trap(7 if store else 5, address)
                offset = address - cfg.ram_base
                if store:
                    ram[offset:offset + width] = registers[rs2].to_bytes(4, "little")[:width]
                    counts["successful_stores"] += 1
                    event.update(event_mem_wmask=lane_mask, event_mem_wdata=write_data)
                    tohost_store = address & ~3 == cfg.test_tohost and read(cfg.test_tohost) != 0
                else:
                    raw = int.from_bytes(ram[offset:offset + width], "little")
                    rd_value = signed(raw, 8 * width) if LOADS[name][2] else raw
                    event.update(event_mem_rmask=lane_mask, event_mem_rdata=raw << (8 * lane))
            elif insn == 0x00000073:
                raise Trap(11, 0)
            elif insn == 0x00100073:
                raise Trap(3, 0)
            elif insn == 0x30200073:
                next_pc = bank.values[0x341]
                bank.values[0x300] = 0x1880 | ((bank.values[0x300] & 0x80) >> 4)
            if rd_value is not None and rd != 0:
                registers[rd] = rd_value & MASK
                event.update(event_rd_write=1, event_rd_addr=rd, event_rd_data=registers[rd])
            counts["retirements"] += 1
        except ResetEpoch:
            registers = [0] * 32
            pc, order, epoch = cfg.reset_pc, 0, epoch + 1
            bank = CSRBank(cfg, counter_checks)
            continue
        except Trap as trap:
            counts["exceptions"] += 1
            bank.values.update({0x341: pc, 0x342: trap.cause, 0x343: trap.tval,
                                0x300: 0x1800 | ((bank.values[0x300] & 8) << 4)})
            next_pc = bank.values[0x305]
            event.update(event_kind=1, event_trap_cause=trap.cause, event_trap_tval=trap.tval)
        prepare_edge()
        bank.finish(event["event_kind"] == 0)
        event.update(bank.snapshot())
        event["event_pc_after"] = next_pc
        events.append(event)
        order += 1
        pc = next_pc
        if tohost_store:
            counts["tohost_value"] = read(cfg.test_tohost)
            return result("pass" if counts["tohost_value"] == 1 else "fail")
    if prefix:
        counts["tohost_value"] = read(cfg.test_tohost)
        return result("timeout")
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
    events, timings = [], []
    last_cycle = 0
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        item = json.loads(line)
        check(set(item) == EVENT_KEYS | TIMING_KEYS, f"trace field set at line {line_number}; epoch_start_cycle is required")
        for key, value in item.items():
            check(type(value) is int and value >= 0, f"nonnumeric/negative trace field {key}")
            bits = 64 if key in TIMING_KEYS or key == "event_order" else 32
            check(value < 1 << bits, f"trace field overflow {key}")
        for key in ("valid", "insn_valid", "rd_write", "mem_valid", "csr_valid", "csr_read", "csr_write"):
            check(item["event_" + key] <= 1, f"invalid trace flag {key}")
        for key in ("rs1_addr", "rs2_addr", "rd_addr"):
            check(item["event_" + key] < 32, f"invalid register field {key}")
        check(item["event_mem_kind"] < 8 and item["event_csr_addr"] < 4096, "invalid trace selector")
        check(item["event_mem_rmask"] < 16 and item["event_mem_wmask"] < 16, "invalid memory masks")
        check(item["event_valid"] == 1 and item["event_kind"] in (0, 1, 2), "invalid event")
        check(last_cycle < item["cycle"] <= cycles, "trace cycles are not strictly increasing/in summary span")
        timings.append({key: item[key] for key in TIMING_KEYS})
        last_cycle = item.pop("cycle")
        item.pop("epoch_start_cycle")
        previous = events[-1] if events else None
        expected_order = previous["event_order"] + 1 if previous and previous["epoch"] == item["epoch"] else 0
        check(item["event_order"] == expected_order, "event_order is not contiguous within reset epoch")
        events.append(item)
    validate_timings(timings)
    return events, timings


class Runner:
    def __init__(self, sim, build_dir, cfg, timeout):
        self.sim = sim
        self.cfg = cfg
        self.timeout = timeout
        self.run_dir = Path(tempfile.mkdtemp(prefix="csr-", dir=build_dir))
        self.results = []
        self.traces = {}
        self.timings = {}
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
            events, timings = read_trace(trace, report["cycles"])
            check(report["retirements"] == sum(e["event_kind"] == 0 for e in events), "retirement accounting")
            check(report["exceptions"] == sum(e["event_kind"] == 1 for e in events), "exception accounting")
            check(report["interrupts"] == 0, "unexpected interrupt in RAM-only CSR suite")
            check(report["resets"] <= 1 and all(t["epoch"] <= report["resets"] for t in timings),
                  "trace reset epochs exceed bench reset count")
            self.traces[name], self.timings[name], self.summaries[name] = events, timings, report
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
            expected = reference(self.cfg, image, fault, fault_addr, reset_after, timings=self.timings[name])
            check(expected.outcome == expected_outcome, "fixture oracle outcome differs from named expectation")
            check(report["outcome"] == expected_outcome, f"unexpected simulator outcome {report['outcome']}")
            check(result["returncode"] == (0 if expected_outcome == "pass" else 1), "unexpected exit status")
            check(report["seed"] == seed and report["req_stall"] == req and report["rsp_stall"] == rsp,
                  "simulator changed requested stall settings/seed")
            check(report["fault"] == fault and report["fault_addr"] == fault_addr and
                  report["reset_after_request"] == reset_after, "simulator changed fault/reset options")
            compare_events(events, expected.events)
            result["counter_checks"] = expected.counter_checks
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

    def coverage(self):
        retired = {name: 0 for name in REQUIRED_RV32I}
        exceptions = {name: 0 for name in REQUIRED_RV32I}
        wfi_retired = 0
        validated = {result["name"] for result in self.results if result["status"] == "pass"}
        for case_name, events in self.traces.items():
            if case_name not in validated:
                continue
            for event in events:
                if not event["event_insn_valid"]:
                    continue
                name = mnemonic(event["event_insn"])
                if event["event_kind"] == 0:
                    if name == "WFI":
                        wfi_retired += 1
                    elif name in retired:
                        retired[name] += 1
                elif (event["event_kind"] == 1 and name in ("ECALL", "EBREAK") and
                      event["event_trap_cause"] == (11 if name == "ECALL" else 3)):
                    exceptions[name] += 1
        observed = sorted(name for name in REQUIRED_RV32I if retired[name] or exceptions[name])
        missing = sorted(set(REQUIRED_RV32I) - set(observed))
        return {
            "scope": "Test-observed mnemonic coverage from oracle-validated simulator traces, not exhaustive ISA coverage",
            "required_count": len(REQUIRED_RV32I), "required": list(REQUIRED_RV32I),
            "observed_count": len(observed), "observed": observed, "missing": missing,
            "retired_counts": retired, "retired_mnemonic_count": sum(value > 0 for value in retired.values()),
            "executed_exception_counts": exceptions, "wfi_retired": wfi_retired,
        }

    def csr_coverage(self):
        retired = {name: 0 for name in REQUIRED_CSR}
        addresses, absent = set(), set()
        counter_totals = {key: 0 for key in ("timed_events", "mcycle_reads", "minstret_reads", "counter_writes")}
        validated = {result["name"] for result in self.results if result["status"] == "pass"}
        for result in self.results:
            if result["name"] in validated:
                for key, value in result.get("counter_checks", {}).items():
                    counter_totals[key] += value
        for case_name, events in self.traces.items():
            if case_name not in validated:
                continue
            for event in events:
                name = mnemonic(event["event_insn"]) if event["event_insn_valid"] else None
                if event["event_kind"] == 0:
                    if name in retired:
                        retired[name] += 1
                    if event["event_csr_valid"]:
                        addresses.add(event["event_csr_addr"])
                elif event["event_kind"] == 1 and event["event_trap_cause"] == 2 and name in CSR_OPS:
                    address = event["event_insn"] >> 20
                    if address not in CSR_ADDRESSES:
                        absent.add(address)
        observed = sorted(name for name, count in retired.items() if count)
        return {
            "scope": "仅统计与独立oracle逐字段匹配且用例通过的真实trace；六Zicsr及MRET独立固定门槛",
            "required_count": 7, "required": list(REQUIRED_CSR), "observed_count": len(observed),
            "observed": observed, "missing": sorted(set(REQUIRED_CSR) - set(observed)), "retired_counts": retired,
            "required_addresses": sorted(CSR_ADDRESSES), "observed_addresses": sorted(addresses),
            "missing_addresses": sorted(CSR_ADDRESSES - addresses), "observed_absent_addresses": sorted(absent),
            "counter_checks": counter_totals,
        }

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
            expected = reference(self.cfg, image, event_limit=len(events), prefix=True, timings=self.timings["watchdog"])
            compare_events(events, expected.events)
            result["counter_checks"] = expected.counter_checks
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


def vector_fixtures(cfg, vectors, emit):
    code = Code(cfg.text)
    capacity = (TEXT_BYTES - (cfg.text - cfg.ram_base)) // 4
    for vector in vectors:
        block = Code(code.pc)
        emit(block, cfg, vector)
        if len(code.words) + len(block.words) + 5 > capacity:
            check(bool(code.words), "single vector exceeds fixture capacity")
            code.finish(cfg)
            yield fixture(cfg, code)
            code = Code(cfg.text)
            block = Code(code.pc)
            emit(block, cfg, vector)
        check(len(block.words) + 5 <= capacity, "single vector exceeds fixture capacity")
        code.words.extend(block.words)
    if code.words:
        code.finish(cfg)
        yield fixture(cfg, code)


def run_vectors(runner, cfg, name, vectors, emit):
    for index, image in enumerate(vector_fixtures(cfg, vectors, emit)):
        baseline = f"rv32i_{name}_{index}_zero"
        runner.case(baseline, image)
        runner.case(f"rv32i_{name}_{index}_stalled", image, seed=37 + index, req=7, rsp=13, same_as=baseline)


def emit_alu_vector(code, cfg, vector):
    name, left, right, rd, rs1, rs2 = vector
    code.li(rs1, left)
    left = left if rs1 else 0
    if name in OP_REG:
        if rs2 != rs1:
            code.li(rs2, right)
        right = left if rs2 == rs1 else right if rs2 else 0
        instruction = alu_register(name, rd, rs1, rs2)
    else:
        instruction = alu_immediate(name, rd, rs1, right)
    code.emit(instruction)
    code.expect(cfg, rd, alu_value(name, left, right) if rd else 0)


def emit_branch_vector(code, cfg, vector):
    name, left, right = vector
    code.li(1, left)
    code.li(2, right)
    code.emit(addi(3, 0, 0))
    code.emit(branch(1, 2, 8, name=name))
    code.emit(addi(3, 0, 1))
    code.expect(cfg, 3, int(not branch_taken(name, left, right)))


def emit_load_vector(code, cfg, vector):
    name, lane, value, rd = vector
    _, width, extend = LOADS[name]
    bits = (1 << (width * 8)) - 1
    word = (0xA55A3CC3 & ~(bits << (lane * 8))) | ((value & bits) << (lane * 8))
    code.li(1, cfg.data + 16)
    code.li(2, word)
    code.emit(sw(2, 1, -16))
    code.emit(load(name, rd, 1, lane - 16))
    expected = signed(value, width * 8) if extend else value & bits
    code.expect(cfg, rd, expected if rd else 0)
    code.li(4, cfg.data)
    code.emit(lw(5, 4))
    code.expect(cfg, 5, word)


def emit_store_vector(code, cfg, vector):
    name, lane, value, alias = vector
    width = STORES[name][1]
    code.li(1, cfg.data + 16)
    code.li(2, 0x13579BDF)
    code.emit(sw(2, 1, -16))
    code.li(2, value)
    source = 1 if alias else 2
    value = cfg.data + 16 if alias else value
    code.emit(store(name, source, 1, lane - 16))
    bits = (1 << (width * 8)) - 1
    expected = (0x13579BDF & ~(bits << (8 * lane))) | ((value & bits) << (8 * lane))
    code.emit(lw(3, 1, -16))
    code.expect(cfg, 3, expected)
    code.expect(cfg, source, value)


def rv32i_directed(runner, cfg):
    vectors = [(name, left, right, 3, 1, 2)
               for name in OP_REG for left in BOUNDARIES for right in BOUNDARIES]
    vectors += [(name, left, immediate, 3, 1, 0)
                for name, (_, f7) in OP_IMM.items() if f7 is None
                for left in BOUNDARIES for immediate in (-2048, -1, 0, 1, 2047)]
    run_vectors(runner, cfg, "alu_boundaries", vectors, emit_alu_vector)
    vectors = []
    for name in ("SLL", "SRL", "SRA", "SLLI", "SRLI", "SRAI"):
        for amount in range(32):
            for value in (0x87654321, BOUNDARIES[amount % len(BOUNDARIES)]):
                vectors.append((name, value, amount, 1, 1, 2))
                if name in OP_REG:
                    vectors.append((name, value, 0xFFFFFFE0 | amount, 2, 1, 2))
        for value in BOUNDARIES:
            for amount in (0, 1, 31):
                vectors.append((name, value, amount, 3, 1, 2))
    run_vectors(runner, cfg, "shifts", vectors, emit_alu_vector)
    vectors = [(name, 0x80000000, MASK, rd, rs1, rs2) for name in OP_REG
               for rd, rs1, rs2 in ((1, 1, 2), (2, 1, 2), (1, 1, 1), (3, 1, 1),
                                    (0, 1, 2), (3, 0, 2), (3, 1, 0))]
    vectors += [(name, MASK, 31 if f7 is not None else -1, rd, rs1, 0)
                for name, (_, f7) in OP_IMM.items() for rd, rs1 in ((1, 1), (0, 1), (3, 0))]
    run_vectors(runner, cfg, "alu_aliases", vectors, emit_alu_vector)
    vectors = [(name, left, right) for name in BRANCHES for left in BOUNDARIES for right in BOUNDARIES]
    run_vectors(runner, cfg, "branches", vectors, emit_branch_vector)
    code = Code(cfg.text)
    for name, start, limit, step, final in (("BEQ", 0, 1, 1, 2), ("BNE", 0, 3, 1, 3),
                                          ("BLT", 0, 3, 1, 3), ("BLTU", 0, 3, 1, 3),
                                          ("BGE", 2, 1, -1, 0), ("BGEU", 2, 1, -1, 0)):
        code.li(1, start)
        code.li(2, limit)
        loop = code.pc
        code.emit(addi(1, 1, step))
        code.emit(branch(1, 2, loop - code.pc, name=name))
        code.expect(cfg, 1, final)
    code.finish(cfg)
    image = fixture(cfg, code)
    runner.case("rv32i_backward_branches_zero", image)
    runner.case("rv32i_backward_branches_stalled", image, seed=24, req=9, rsp=15,
                same_as="rv32i_backward_branches_zero")
    for name in ("BLT", "BGE", "BLTU", "BGEU"):
        for taken in (False, True):
            left, right = next((left, right) for left, right in ((0x80000000, 1), (1, 0x80000000))
                               if branch_taken(name, left, right) == taken)
            code = Code(cfg.text)
            code.li(1, left)
            code.li(2, right)
            pc = code.emit(branch(1, 2, 2, name=name))
            code.finish(cfg)
            runner.case(f"rv32i_{name.lower()}_{'taken' if taken else 'untaken'}_pc_plus_2",
                        fixture(cfg, code, observe_regs=(1, 2)), req=5, rsp=11,
                        expected_outcome="fail" if taken else "pass", trap=(pc, 0, pc + 2) if taken else None)
    vectors = []
    values = {1: (0, 1, 0x7F, 0x80, 0xFF), 2: (0, 1, 0x7FFF, 0x8000, 0xFFFF), 4: BOUNDARIES}
    for name, (_, width, _) in LOADS.items():
        vectors += [(name, lane, value, 3) for lane in range(0, 4, width) for value in values[width]]
        vectors += [(name, 4 - width, values[width][-1], rd) for rd in (0, 1)]
    run_vectors(runner, cfg, "load_lanes", vectors, emit_load_vector)
    vectors = [(name, lane, value, False) for name, (_, width) in STORES.items()
               for lane in range(0, 4, width) for value in (0, 1, 0x80, 0xFF, 0x8000, 0xFFFF, 0x89ABCDEF)]
    vectors += [(name, lane, 0, True) for name, (_, width) in STORES.items() for lane in range(0, 4, width)]
    run_vectors(runner, cfg, "store_lanes", vectors, emit_store_vector)
    code = Code(cfg.text)
    code.li(1, cfg.ram_base + cfg.ram_bytes)
    word = 0x80FF8000
    code.li(2, word)
    code.emit(sw(2, 1, -4))
    for name, (_, width, extend) in LOADS.items():
        code.emit(load(name, 3, 1, -width))
        raw = word >> ((4 - width) * 8)
        code.expect(cfg, 3, signed(raw, 8 * width) if extend else raw)
        code.emit(load(name, 0, 1, -width))
    for name, value, expected in (("SB", 0xAABBCCFF, 0xFFFF8000), ("SH", 0x12348000, 0x80008000)):
        code.li(2, value)
        code.emit(store(name, 2, 1, -STORES[name][1]))
        code.emit(lw(3, 1, -4))
        code.expect(cfg, 3, expected)
    code.finish(cfg)
    image = fixture(cfg, code)
    runner.case("rv32i_last_byte_halfword_zero", image)
    runner.case("rv32i_last_byte_halfword_stalled", image, seed=90, req=9, rsp=17,
                same_as="rv32i_last_byte_halfword_zero")


def rv32i_faults(runner, cfg):
    outside = (cfg.ram_base + cfg.ram_bytes) & MASK
    for name in (*LOADS, *STORES):
        is_store = name in STORES
        width = STORES[name][1] if is_store else LOADS[name][1]
        instruction = store(name, 2, 1) if is_store else load(name, 2, 1)
        addresses = [("ram_end", outside, 7 if is_store else 5),
                     ("below_ram", (cfg.ram_base - width) & MASK, 7 if is_store else 5)]
        if width > 1:
            addresses += [("misaligned_ram", cfg.data + 1, 6 if is_store else 4),
                          ("misaligned_ram_end", outside + 1, 6 if is_store else 4),
                          ("misaligned_unmapped", MASK, 6 if is_store else 4)]
        for label, address, cause in addresses:
            def setup(code, address=address):
                code.li(1, address)
                code.li(2, 0xAABBCCDD)
            image, pc = single_fixture(cfg, instruction, setup, cfg.data if is_store else None,
                                       {cfg.data: 0x13579BDF}, observe_regs=(1, 2))
            runner.case(f"rv32i_{name.lower()}_{label}", image, req=4, rsp=9,
                        fault="store" if is_store else "load", fault_addr=address,
                        expected_outcome="fail", trap=(pc, cause, address))
        if not is_store:
            image, pc = single_fixture(cfg, load(name, 0, 1), lambda code: code.li(1, outside), observe_regs=(0, 1))
            runner.case(f"rv32i_{name.lower()}_x0_access_fault", image, req=3, rsp=8,
                        expected_outcome="fail", trap=(pc, 5, outside))
        variants = [(lane, 2) for lane in range(0, 4, width)] if is_store else [(4 - width, rd) for rd in (0, 1, 2)]
        for lane, rd in variants:
            address = cfg.data + lane
            def setup(code, address=address):
                code.li(1, address)
                code.li(2, 0xAABBCCDD)
            instruction = store(name, 2, 1) if is_store else load(name, rd, 1)
            image, pc = single_fixture(cfg, instruction, setup, cfg.data if is_store else None,
                                       {cfg.data: 0x13579BDF}, observe_regs=(0, 1, 2))
            baseline = f"rv32i_error_{name.lower()}_lane_{lane}_rd_{rd}_zero"
            for stalled in (False, True):
                runner.case(baseline.replace("_zero", "_stalled") if stalled else baseline, image,
                            seed=91, req=9 if stalled else 0, rsp=17 if stalled else 0,
                            fault="store" if is_store else "load", fault_addr=address,
                            expected_outcome="fail", trap=(pc, 7 if is_store else 5, address),
                            same_as=baseline if stalled else None)
    for is_store in (False, True):
        instruction = store("SW", 2, 1) if is_store else load("LW", 2, 1)
        instruction = (instruction & ~(7 << 12)) | (3 << 12)
        def setup(code):
            code.li(1, outside + 1)
            code.li(2, 0xAABBCCDD)
        image, pc = single_fixture(cfg, instruction, setup, cfg.data, {cfg.data: 0x13579BDF}, observe_regs=(1, 2))
        runner.case(f"rv32i_illegal_{'store' if is_store else 'load'}_before_address", image, req=4, rsp=9,
                    expected_outcome="fail", trap=(pc, 2, 0))


def random_fixture(cfg, seed, batch):
    rng = random.Random((seed << 8) | batch)
    code = Code(cfg.text)
    values = [0] + [rng.getrandbits(32) for _ in range(8)]
    for register in range(1, 9):
        code.li(register, values[register])
    base = cfg.data + 32
    code.li(20, base)
    initial = {cfg.data + 4 * index: rng.getrandbits(32) for index in range(16)}
    memory = bytearray().join(value.to_bytes(4, "little") for value in initial.values())
    operations = list(OP_REG) + list(OP_IMM) + list(LOADS) + list(STORES) + list(BRANCHES)
    rng.shuffle(operations)
    for name in operations:
        rs1, rs2, rd = (rng.randrange(9) for _ in range(3))
        if name in OP_REG or name in OP_IMM:
            if name in OP_REG:
                instruction = alu_register(name, rd, rs1, rs2)
                right = values[rs2]
            else:
                right = rng.randrange(32) if OP_IMM[name][1] is not None else rng.randint(-2048, 2047)
                instruction = alu_immediate(name, rd, rs1, right)
            result = alu_value(name, values[rs1], right)
            code.emit(instruction)
            if rd:
                values[rd] = result
            code.expect(cfg, rd, values[rd])
        elif name in BRANCHES:
            code.emit(addi(24, 0, 0))
            code.emit(branch(rs1, rs2, 8, name=name))
            code.emit(addi(24, 0, 1))
            code.expect(cfg, 24, int(not branch_taken(name, values[rs1], values[rs2])))
        else:
            is_store = name in STORES
            width = STORES[name][1] if is_store else LOADS[name][1]
            offset = rng.randrange(len(memory) // width) * width
            address = cfg.data + offset
            check(cfg.contains(address, width) and address >= cfg.data and address + width <= cfg.data + 64,
                  "random memory access escaped scratch RAM")
            immediate = address - base
            if is_store:
                word_offset = offset & ~3
                word_immediate = cfg.data + word_offset - base
                before = bytes(memory[word_offset:word_offset + 4])
                code.emit(lw(22, 20, word_immediate))
                code.emit(store(name, rs2, 20, immediate))
                memory[offset:offset + width] = values[rs2].to_bytes(4, "little")[:width]
                code.emit(lw(23, 20, word_immediate))
                code.expect(cfg, 23, int.from_bytes(memory[word_offset:word_offset + 4], "little"))
                code.emit(sw(22, 20, word_immediate))
                memory[word_offset:word_offset + 4] = before
                code.emit(lw(23, 20, word_immediate))
                code.expect(cfg, 23, int.from_bytes(before, "little"))
            else:
                raw = int.from_bytes(memory[offset:offset + width], "little")
                result = signed(raw, width * 8) & MASK if LOADS[name][2] else raw
                code.emit(load(name, rd, 20, immediate))
                if rd:
                    values[rd] = result
                code.expect(cfg, rd, values[rd])
    anchor, key = rng.getrandbits(32), rng.getrandbits(32)
    code.li(6, anchor)
    code.li(7, key)
    value = anchor
    for name in ("XOR", "ADD", "SUB", "XOR"):
        code.emit(alu_register(name, 6, 6, 7))
        value = alu_value(name, value, key)
        code.expect(cfg, 6, value)
    check(value == anchor, "random ALU inverse sequence failed")
    code.expect(cfg, 6, anchor)
    for address, value in initial.items():
        code.emit(lw(23, 20, address - base))
        code.expect(cfg, 23, value)
    code.finish(cfg)
    return fixture(cfg, code, initial=initial)


def rv32i_randomized(runner, cfg):
    for seed in RANDOM_SEEDS:
        for batch in range(2):
            image = random_fixture(cfg, seed, batch)
            check(image.elf == random_fixture(cfg, seed, batch).elf, "random fixture is not reproducible")
            baseline = f"rv32i_random_seed_{seed}_batch_{batch}_zero"
            runner.case(baseline, image, seed=seed)
            runner.case(baseline.replace("_zero", "_stalled"), image, seed=seed, req=11, rsp=23, same_as=baseline)


def run_csr_vectors(runner, cfg, name, vectors, emit):
    for index, image in enumerate(vector_fixtures(cfg, vectors, emit)):
        baseline = f"csr_{name}_{index}_zero"
        runner.case(baseline, image)
        runner.case(f"csr_{name}_{index}_stalled", image, seed=83 + index, req=13, rsp=19, same_as=baseline)


def emit_csr_operation(code, cfg, vector):
    name, rd, source, value = vector
    initial = 0xA5A55A5A
    code.li(3, initial)
    code.emit(csr_instruction("CSRRW", 0, 0x340, 3))
    if rd:
        code.li(rd, 0xDEADBEEF)
    if source:
        code.li(source, value)
    code.emit(csr_instruction(name, rd, 0x340, source))
    operand = source if name.endswith("I") else value if source else 0
    expected = operand if name in ("CSRRW", "CSRRWI") else (
        initial | operand if name in ("CSRRS", "CSRRSI") else initial & ~operand)
    code.expect(cfg, rd, initial if rd else 0)
    code.emit(csr_instruction("CSRRS", 12, 0x340))
    code.expect(cfg, 12, expected)


def emit_csr_address(code, cfg, address):
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    for counter in (0xB00, 0xB80, 0xB02, 0xB82):
        code.emit(csr_instruction("CSRRW", 0, counter))
    code.emit(csr_instruction("CSRRS", 2, address))
    value = {0x300: 0x1800, 0x301: 0x40000100, 0x305: cfg.mtvec_reset, 0x320: 5}.get(address, 0)
    code.expect(cfg, 2, value)


def emit_csr_mask(code, cfg, vector):
    address, candidate, value = vector
    code.li(1, candidate)
    code.emit(csr_instruction("CSRRW", 2, address, 1))
    code.emit(csr_instruction("CSRRS", 3, address))
    code.expect(cfg, 3, value)
    if address == 0x305:
        code.li(1, cfg.mtvec_reset)
        code.emit(csr_instruction("CSRRW", 0, address, 1))


def emit_csr_stub(code, cfg, vector):
    address, name = vector
    code.li(1, MASK)
    code.emit(csr_instruction(name, 2, address, 31 if name.endswith("I") else 1))
    code.expect(cfg, 2, 0)
    code.emit(csr_instruction("CSRRS", 2, address))
    code.expect(cfg, 2, 0)


def csr_directed(runner, cfg):
    vectors = [(name, rd, source, value) for name in CSR_OPS
               for rd, source, value in ((2, 1, 0x12345678), (0, 1, MASK), (2, 0, MASK),
                                         (2, 1, 0), (1, 1, 0x89ABCDEF), (0, 0, 0), (2, 31, MASK))]
    run_csr_vectors(runner, cfg, "operations", vectors, emit_csr_operation)
    addresses = [0x300, 0x301, 0x304, 0x305, 0x310, 0x320, 0x340, 0x341, 0x342, 0x343, 0x344,
                 0xB00, 0xB80, 0xB02, 0xB82, *range(0xF11, 0xF16), *range(0xB03, 0xB20),
                 *range(0xB83, 0xBA0), *range(0x323, 0x340)]
    check(set(addresses) == CSR_ADDRESSES, "CSR fixture address inventory differs from complete spec7 map")
    run_csr_vectors(runner, cfg, "address_map", addresses, emit_csr_address)
    stubs = [0x310, 0x344, *range(0xB03, 0xB20), *range(0xB83, 0xBA0), *range(0x323, 0x340)]
    run_csr_vectors(runner, cfg, "zero_stubs", [(address, name) for address in stubs for name in CSR_OPS], emit_csr_stub)
    masks = [(0x301, value, 0x40000100) for value in (0, MASK, 0x40000101, 0x80000000)]
    for value in (0, MASK, 0x888, 0x1800, 0x80, 8, 5, 2, *(1 << bit for bit in range(32))):
        masks += [(0x300, value, 0x1800 | (value & 0x88)), (0x304, value, value & 0x888),
                  (0x320, value, value & 5), (0x341, value, value & 0xFFFFFFFC),
                  (0x305, value, value & 0xFFFFFFFC)]
    for interrupt in (0, 0x80000000):
        for cause in (*range(32), *(1 << bit | 3 for bit in range(5, 31)), 0x7FFFFFFF):
            legal = (3, 7, 11) if interrupt else (0, 1, 2, 3, 4, 5, 6, 7, 11)
            masks.append((0x342, interrupt | cause, interrupt | (cause if cause in legal else 3 if interrupt else 0)))
    masks += [(address, value, value) for address in (0x340, 0x343) for value in BOUNDARIES]
    run_csr_vectors(runner, cfg, "masks", masks, emit_csr_mask)
    for address in range(0xF11, 0xF16):
        code = Code(cfg.text)
        for name in ("CSRRS", "CSRRC", "CSRRSI", "CSRRCI"):
            for rd in (0, 2):
                code.li(2, 0xDEADBEEF)
                code.emit(csr_instruction(name, rd, address))
                code.expect(cfg, 2, 0 if rd else 0xDEADBEEF)
        code.finish(cfg)
        runner.case(f"csr_identity_{address:03x}_suppressed_writes", fixture(cfg, code), req=5, rsp=9)
        attempts = [(name, rd, source, value) for name in CSR_OPS for rd in (0, 2)
                    for source, value in ((1, 0), (1, MASK))]
        attempts += [(name, rd, 0, 0) for name in ("CSRRW", "CSRRWI") for rd in (0, 2)]
        attempts += [(name, 1, 1, 0) for name in ("CSRRW", "CSRRS", "CSRRC")]
        for index, (name, rd, source, value) in enumerate(attempts):
            def setup(code, value=value):
                code.li(1, value)
                code.li(2, 0xDEADBEEF)
            image, pc = single_fixture(cfg, csr_instruction(name, rd, address, source), setup, observe_regs=(1, 2))
            runner.case(f"csr_identity_{address:03x}_forbidden_{index}", image, req=3, rsp=7,
                        expected_outcome="fail", trap=(pc, 2, 0))
    absent = sorted({0x000, 0x001, 0x002, 0x003, 0x008, 0x009, 0x00A, 0x00F,
                     0x100, 0x104, 0x105, 0x140, 0x141, 0x142, 0x143, 0x144, 0x180,
                     0x200, 0x280, 0x600, 0x680, 0x302, 0x303, 0x306, 0x30A, 0x312, 0x31A,
                     0x321, 0x322, 0x345, 0x34A, 0x3A0, 0x3AF, 0x3B0, 0x3EF,
                     0x7A0, 0x7A1, 0x7B0, 0x7B1, 0xB01, 0xB20, 0xB7F, 0xB81, 0xBA0,
                     0xF10, 0xF16, 0xFFF, *range(0xC00, 0xC20), *range(0xC80, 0xCA0),
                     *range(0x723, 0x740)})
    check(not set(absent) & CSR_ADDRESSES, "absent-CSR fixture contains implemented address")
    for address in absent:
        for name, rd, source in (("CSRRS", 2, 0), ("CSRRW", 0, 0)):
            image, pc = single_fixture(cfg, csr_instruction(name, rd, address, source),
                                       lambda code: code.li(2, 0xDEADBEEF), observe_regs=(2,))
            runner.case(f"csr_absent_{address:03x}_{name.lower()}", image, req=2, rsp=5,
                        expected_outcome="fail", trap=(pc, 2, 0))


def csr_return_fixture(cfg, instruction, status, relocated):
    code = Code(cfg.text)
    vector = cfg.ram_base + 0x600 if relocated else cfg.mtvec_reset
    for address, value in ((0x300, status), (0x340, 0x12345678), (0x305, vector | 3)):
        code.li(1, value)
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    fault_pc = code.emit(instruction)
    for address, value in ((0x300, 0x1880 | (status & 8)), (0x341, fault_pc + 4),
                           (0x342, 11 if instruction == 0x73 else 2), (0x343, 0), (0x340, 0x12345678)):
        code.emit(csr_instruction("CSRRS", 2, address))
        code.expect(cfg, 2, value)
    code.emit(csr_instruction("CSRRS", 2, 0xB02))
    code.finish(cfg)
    handler = Code(vector)
    for register, address, value in ((10, 0x342, 11 if instruction == 0x73 else 2),
                                     (11, 0x341, fault_pc), (12, 0x343, 0),
                                     (13, 0x300, 0x1800 | ((status & 8) << 4)), (14, 0x340, 0x12345678)):
        handler.emit(csr_instruction("CSRRS", register, address))
        handler.expect(cfg, register, value)
    handler.emit(csr_instruction("CSRRS", 15, 0xB02))
    handler.emit(addi(11, 11, 4))
    handler.emit(csr_instruction("CSRRW", 0, 0x341, 11))
    handler.emit(0x30200073)
    image = fixture(cfg, code, extra_blocks=(handler,)) if relocated else fixture(cfg, code, handler=handler)
    return image, fault_pc


def csr_traps(runner, cfg):
    for instruction, label in ((0x73, "ecall"), (0, "illegal")):
        for status in (0, 8, 0x80, 0x88):
            for relocated in (False, True):
                image, pc = csr_return_fixture(cfg, instruction, status, relocated)
                baseline = f"csr_return_{label}_{status:02x}_{int(relocated)}_zero"
                runner.case(baseline, image, trap=(pc, 11 if instruction == 0x73 else 2, 0))
                runner.case(baseline.replace("_zero", "_stalled"), image, req=11, rsp=17,
                            trap=(pc, 11 if instruction == 0x73 else 2, 0), same_as=baseline)
    for status in (0, 8, 0x80, 0x88):
        code = Code(cfg.text)
        for address, value in ((0x300, status), (0x340, MASK), (0x342, 7), (0x343, 0x12345678)):
            code.li(1, value)
            code.emit(csr_instruction("CSRRW", 0, address, 1))
        target = code.pc + 20
        code.li(1, target | 3)
        code.emit(csr_instruction("CSRRW", 0, 0x341, 1))
        code.emit(0x30200073)
        code.emit(0)
        for address, value in ((0x300, 0x1880 | ((status & 0x80) >> 4)), (0x341, target),
                               (0x340, MASK), (0x342, 7), (0x343, 0x12345678)):
            code.emit(csr_instruction("CSRRS", 2, address))
            code.expect(cfg, 2, value)
        code.emit(csr_instruction("CSRRS", 3, 0xB02))
        code.finish(cfg)
        runner.case(f"csr_direct_mret_{status:02x}", fixture(cfg, code), req=9, rsp=13)
    outside = (cfg.ram_base + cfg.ram_bytes) & MASK
    code = Code(cfg.text)
    code.li(1, outside | 3)
    code.emit(csr_instruction("CSRRW", 0, 0x341, 1))
    code.emit(csr_instruction("CSRRWI", 0, 0x300, 8))
    code.emit(0x30200073)
    handler = Code(cfg.mtvec_reset)
    for address in (0xB02, 0x341, 0x342, 0x343, 0x300):
        handler.emit(csr_instruction("CSRRS", 2, address))
    handler.finish(cfg, 2)
    runner.case("csr_mret_then_fetch_fault", fixture(cfg, code, handler=handler), req=7, rsp=11,
                expected_outcome="fail", trap=(outside, 1, outside))


def counter_frozen_fixture(cfg):
    code = Code(cfg.text)
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    for address, value in ((0xB00, 0x89ABCDEF), (0xB80, 0x12345678), (0xB02, MASK), (0xB82, MASK)):
        code.li(1, value)
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    for address in (0xB00, 0xB80, 0xB02, 0xB82):
        for name in CSR_OPS:
            code.li(1, 0x80000001)
            code.emit(csr_instruction(name, 1, address, 7 if name.endswith("I") else 1))
            code.emit(csr_instruction("CSRRS", 2, address))
    code.emit(0x10500073)
    code.emit(csr_instruction("CSRRS", 2, 0xB02))
    code.finish(cfg)
    return fixture(cfg, code)


def counter_retirement_fixture(cfg):
    code = Code(cfg.text)
    code.emit(csr_instruction("CSRRS", 2, 0xB02))
    code.expect(cfg, 2, 1)
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    for address, value in ((0xB82, 7), (0xB02, MASK)):
        code.li(1, value)
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 0))
    code.emit(csr_instruction("CSRRWI", 4, 0xB82, 9))
    code.emit(csr_instruction("CSRRS", 10, 0xB02))
    code.emit(csr_instruction("CSRRS", 11, 0xB82))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    for register, value in ((4, 7), (10, MASK), (11, 10)):
        code.expect(cfg, register, value)
    for address, value in ((0xB02, 2), (0xB82, 10)):
        code.emit(csr_instruction("CSRRS", 2, address))
        code.expect(cfg, 2, value)
    code.li(1, MASK)
    for address in (0xB02, 0xB82):
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 0))
    code.emit(csr_instruction("CSRRWI", 0, 0xB02, 0))
    code.emit(csr_instruction("CSRRS", 12, 0xB82))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    code.expect(cfg, 12, MASK)
    code.li(1, MASK)
    for address in (0xB02, 0xB82):
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 0))
    code.emit(0x10500073)
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    for address, value in ((0xB02, 1), (0xB82, 0)):
        code.emit(csr_instruction("CSRRS", 2, address))
        code.expect(cfg, 2, value)
    for inhibit in (1, 4, 0, 5, 4, 1, 0):
        code.emit(csr_instruction("CSRRWI", 2, 0x320, inhibit))
        code.emit(csr_instruction("CSRRS", 3, 0xB02))
        code.emit(0x10500073)
        code.emit(0x0000000F)
        code.emit(addi(0, 0, 0))
        code.emit(csr_instruction("CSRRS", 4, 0xB02))
    for address in (0xB02, 0xB82):
        for name in CSR_OPS:
            code.li(1, 0x80000001)
            code.emit(csr_instruction(name, 1, address, 3 if name.endswith("I") else 1))
            code.emit(csr_instruction("CSRRS", 6, 0xB02))
            code.emit(csr_instruction("CSRRS", 7, 0xB82))
        code.emit(addi(1, 0, 0))
        for name in ("CSRRS", "CSRRC"):
            for source in (1, 0):
                code.emit(csr_instruction(name, 2, address, source))
                code.emit(csr_instruction("CSRRS", 3, 0xB02))
                code.emit(csr_instruction("CSRRS", 4, 0xB82))
    code.finish(cfg)
    return fixture(cfg, code)


def counter_live_fixture(cfg):
    code = Code(cfg.text)
    code.li(20, cfg.data)
    for address in (0xB00, 0xB80, 0xB02, 0xB82):
        code.emit(csr_instruction("CSRRS", 2, address))
    for address, value in ((0xB80, 7), (0xB00, MASK), (0xB80, 0x12345678)):
        code.li(1, value)
        code.emit(csr_instruction("CSRRW", 3, address, 1))
        code.emit(csr_instruction("CSRRS", 4, 0xB00))
        code.emit(csr_instruction("CSRRS", 5, 0xB80))
    for address in (0xB00, 0xB80):
        for name in CSR_OPS:
            code.li(1, 0x80000001)
            code.emit(csr_instruction(name, 1, address, 3 if name.endswith("I") else 1))
            code.emit(sw(1, 20))
            code.emit(lw(2, 20))
            code.emit(csr_instruction("CSRRS", 3, 0xB00))
            code.emit(csr_instruction("CSRRS", 4, 0xB80))
        code.emit(addi(1, 0, 0))
        for name in ("CSRRW", "CSRRS", "CSRRC", "CSRRWI", "CSRRSI", "CSRRCI"):
            for source in (0, 1):
                code.emit(csr_instruction(name, 0, address, source))
                code.emit(csr_instruction("CSRRS", 3, 0xB00))
                code.emit(csr_instruction("CSRRS", 4, 0xB80))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 5))
    code.li(1, MASK)
    for address in (0xB00, 0xB80):
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    code.emit(csr_instruction("CSRRWI", 0, 0x320, 0))
    for inhibit in (0, 1, 4, 5, 4, 1, 0):
        code.emit(csr_instruction("CSRRS", 1, 0xB00))
        code.emit(csr_instruction("CSRRS", 2, 0xB80))
        code.emit(csr_instruction("CSRRWI", 3, 0x320, inhibit))
        code.emit(csr_instruction("CSRRS", 4, 0xB00))
        code.emit(csr_instruction("CSRRS", 5, 0xB80))
        code.emit(csr_instruction("CSRRS", 6, 0xB02))
        code.emit(0x10500073)
        code.emit(0x0000000F)
        code.emit(addi(0, 0, 7))
        code.emit(csr_instruction("CSRRS", 7, 0xB00))
        code.emit(csr_instruction("CSRRS", 8, 0xB02))
    code.finish(cfg)
    return fixture(cfg, code)


def counter_exception_fixture(cfg):
    code = Code(cfg.text)
    code.li(20, cfg.data)
    code.li(1, 0x88)
    code.emit(csr_instruction("CSRRW", 0, 0x300, 1))
    pcs = {}
    for label, instruction in (("ecall", 0x73), ("ebreak", 0x00100073), ("illegal", 0),
                                ("misaligned", lw(2, 20, 1)), ("load", lw(2, 20)),
                                ("store", sw(2, 20)), ("fetch", addi(2, 0, 7)),
                                ("wfi", 0x10500073), ("fence", 0x0000000F), ("hint", addi(0, 0, 0))):
        code.emit(csr_instruction("CSRRS", 3, 0xB02))
        pcs[label] = code.emit(instruction)
        code.emit(csr_instruction("CSRRS", 4, 0xB02))
        code.emit(csr_instruction("CSRRS", 5, 0xB00))
    code.finish(cfg)
    handler = Code(cfg.mtvec_reset)
    for register, address in ((10, 0xB02), (11, 0xB00), (12, 0x342), (13, 0x343), (14, 0x341), (15, 0x300)):
        handler.emit(csr_instruction("CSRRS", register, address))
    handler.emit(addi(14, 14, 4))
    handler.emit(csr_instruction("CSRRW", 0, 0x341, 14))
    handler.emit(0x30200073)
    return fixture(cfg, code, handler=handler), pcs


def counter_reset_fixture(cfg):
    code = Code(cfg.text)
    for address in (0xB00, 0xB80, 0xB02, 0xB82, 0x300, 0x301, 0x304, 0x305, 0x310, 0x320,
                    0x340, 0x341, 0x342, 0x343, 0x344):
        code.emit(csr_instruction("CSRRS", 2, address))
    for address, value in ((0x300, 0x88), (0x304, MASK), (0x305, cfg.ram_base + 0x600),
                           (0x340, 0x12345678), (0x341, cfg.text), (0x342, 0x80000007), (0x343, MASK),
                           (0x320, 5), (0xB00, MASK), (0xB80, 0x12345678), (0xB02, MASK), (0xB82, MASK)):
        code.li(1, value)
        code.emit(csr_instruction("CSRRW", 0, address, 1))
    code.li(20, cfg.data)
    code.emit(lw(2, 20))
    code.emit(addi(2, 2, 1))
    code.emit(sw(2, 20))
    code.emit(sw(2, 20, 4))
    reset_request = 1 + len(code.words) + 3
    code.emit(lw(3, 20, 4))
    for address in (0xB00, 0xB80, 0xB02, 0xB82):
        code.emit(csr_instruction("CSRRS", 4, address))
    code.finish(cfg)
    handler = Code(cfg.ram_base + 0x600)
    handler.finish(cfg, 2)
    return fixture(cfg, code, extra_blocks=(handler,)), reset_request


def csr_counters(runner, cfg):
    # 零 stall 下连续 CSR 的 COMMIT 间隔为 6 周期；第二次低半写入
    # 恰逢 pre-edge 低半 0xffffffff，必须取消整个 counter 的自动进位。
    code = Code(cfg.text)
    code.emit(csr_instruction("CSRRWI", 0, 0xB80, 7))
    code.li(1, 0xFFFFFFFA)
    code.emit(csr_instruction("CSRRW", 0, 0xB00, 1))
    code.emit(csr_instruction("CSRRWI", 2, 0xB00, 0))
    code.emit(csr_instruction("CSRRS", 3, 0xB80))
    code.expect(cfg, 2, MASK)
    code.expect(cfg, 3, 7)
    code.finish(cfg)
    runner.case("csr_mcycle_low_write_at_carry", fixture(cfg, code))
    for label, image in (("frozen", counter_frozen_fixture(cfg)), ("retirement", counter_retirement_fixture(cfg))):
        baseline = f"csr_counter_{label}_zero"
        runner.case(baseline, image)
        for seed, req, rsp in ((11, 17, 0), (23, 0, 31), (47, 19, 29)):
            runner.case(f"csr_counter_{label}_{seed}", image, seed=seed, req=req, rsp=rsp, same_as=baseline)
    live = counter_live_fixture(cfg)
    for seed, req, rsp in ((0, 0, 0), (3, 23, 0), (19, 0, 37), (61, 11, 29), (MASK, 63, 71)):
        runner.case(f"csr_counter_live_{seed}", live, seed=seed, req=req, rsp=rsp)
    image, pcs = counter_exception_fixture(cfg)
    for fault in (None, "fetch", "load", "store"):
        for seed, req, rsp in ((0, 0, 0), (91, 17, 23)):
            address = pcs["fetch"] if fault == "fetch" else cfg.data if fault else None
            runner.case(f"csr_counter_traps_{fault or 'ordinary'}_{seed}", image, seed=seed, req=req, rsp=rsp,
                        fault=fault, fault_addr=address)
    image, nth = counter_reset_fixture(cfg)
    for req, rsp in ((0, 0), (13, 29)):
        runner.case(f"csr_counter_reset_pending_{req}_{rsp}", image, seed=71, req=req, rsp=rsp, reset_after=nth)
    runner.case("csr_counter_reset_first_fetch", live, seed=59, req=11, rsp=17, reset_after=1)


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
        "fence_i": 0x0000100F, "mret_nonzero_rd": 0x302000F3, "mul": 0x020000B3,
        "op_near_funct7": 0x420000B3, "op_near_funct3": 0x400010B3,
        "slli_near_funct7": 0x40001093, "shift_bit25": 0x02001013,
        "jalr_near_funct3": 0x000010E7, "ecall_nonzero_rd": 0x000000F3,
        "ecall_nonzero_rs1": 0x00008073, "ebreak_nonzero_rs1": 0x00108073,
        "wfi_nonzero_rd": 0x105000F3, "reserved_branch_2": 0x00002063,
        "reserved_load_x0": 0x00003003, "reserved_store": 0x00003023,
        "reserved_branch_3": 0x00003063, "reserved_load_6": 0x00006003,
        "reserved_load_7": 0x00007003,
        "lr": 0x100020AF, "malformed_lr": 0x101020AF, "sc": 0x180020AF,
        "amoadd": 0x000020AF, "compressed_word": 0x00000001,
        "long_encoding": 0x0000001F, "zero_word": 0, "all_ones": MASK,
    }
    for funct3 in (1, 2, 3, 5, 6, 7):
        illegal["csr_funct3_" + str(funct3)] = 0x30600073 | (funct3 << 12) | (1 << 7)
    illegal["csr_discard_read"] = 0x30601073
    illegal["mret_nonzero_rs1"] = 0x30208073
    illegal["mret_reserved_funct3"] = 0x30204073
    illegal["mret_wrong_immediate"] = 0x30300073
    for funct3 in (4, 5, 6, 7):
        illegal[f"reserved_store_{funct3}"] = (funct3 << 12) | 0x23
    for funct3 in range(2, 8):
        illegal[f"reserved_misc_mem_{funct3}"] = (funct3 << 12) | 0x0F
    for name, (funct3, funct7) in OP_REG.items():
        for bit in range(7):
            reserved = funct7 ^ (1 << bit)
            if (funct3, reserved) not in OP_REG.values():
                illegal[f"{name.lower()}_funct7_bit_{bit}_x0"] = (
                    (reserved << 25) | (2 << 20) | (1 << 15) | (funct3 << 12) | 0x33)
    for name in ("SLLI", "SRLI", "SRAI"):
        funct3, funct7 = OP_IMM[name]
        for bit in range(7):
            reserved = funct7 ^ (1 << bit)
            if (funct3, reserved) not in OP_IMM.values():
                illegal[f"{name.lower()}_funct7_bit_{bit}_x0"] = (
                    (reserved << 25) | (31 << 20) | (1 << 15) | (funct3 << 12) | 0x13)
    for name, instruction in illegal.items():
        check(mnemonic(instruction) is None or
              (mnemonic(instruction) in CSR_OPS and instruction >> 20 not in CSR_ADDRESSES),
              "obsolete illegal test: " + name)
        def setup(code):
            code.li(1, cfg.data + 1)
            code.li(2, 0xAABBCCDD)
        image, pc = single_fixture(cfg, instruction, setup, cfg.data, {cfg.data: 0x13579BDF}, observe_regs=(0, 1, 2))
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
    code.emit(addi(20, 20, 0))  # reset后先观察清零，再重新初始化。
    code.emit(addi(20, 0, 99))  # 后续请求被取消时保持非零，验证reset清除GPR。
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
    rv32i_directed(runner, cfg)
    rv32i_faults(runner, cfg)
    rv32i_randomized(runner, cfg)
    csr_directed(runner, cfg)
    csr_traps(runner, cfg)
    csr_counters(runner, cfg)


def main():
    parser = argparse.ArgumentParser(description="KV32 CSR/RV32I定向及随机fixtures：独立40条RV32I与六Zicsr+MRET覆盖门槛；不调用构建、编译器或汇编器")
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
    coverage = runner.coverage()
    runner.results.append({"name": "required_rv32i_coverage", "status": "fail" if coverage["missing"] else "pass",
                           "missing": coverage["missing"],
                           **({"error": "missing observed instructions: " + ", ".join(coverage["missing"])}
                              if coverage["missing"] else {})})
    csr_coverage = runner.csr_coverage()
    runner.results.append({"name": "required_csr_coverage", "status": "fail" if csr_coverage["missing"] else "pass",
                           "missing": csr_coverage["missing"],
                           **({"error": "missing observed CSR instructions: " + ", ".join(csr_coverage["missing"])}
                              if csr_coverage["missing"] else {})})
    runner.results.append({"name": "required_csr_address_coverage",
                           "status": "fail" if csr_coverage["missing_addresses"] else "pass",
                           "missing": csr_coverage["missing_addresses"]})
    failed = sum(item["status"] != "pass" for item in runner.results)
    status = int(failed != 0 or fatal is not None)
    results = {
        "schema_version": 1, "suite": "kv32-csr", "fixture_version": 3,
        "generator": "标准库RV32I/Zicsr编码器与独立Python指令/计数器oracle，非编译固件",
        "config": cfg.__dict__, "sim": str(sim), "sim_sha256": hashlib.sha256(sim.read_bytes()).hexdigest(),
        "python": sys.version, "host": platform.platform(), "run_directory": str(runner.run_dir),
        "coverage": coverage, "csr_coverage": csr_coverage,
        "counter_timing_checks": {
            "metadata_required": sorted(TIMING_KEYS), "initial_epoch_start_cycle": 2,
            "model": "reset后64位counter为0；以前事件post值加cycle差减1得到COMMIT/TRAP的pre值；不输入RTL CSR返回值",
            "edge_rules": "旧CY/IR决定本edge自动递增；任一half显式写覆盖整个counter本edge递增，另一half保持pre值；异常不retire",
            "read_rules": "CSR read/RMW读取COMMIT preedge；所有架构字段精确比较；无时间的live mcycle读取直接报错",
            "epoch_rules": "同epoch的start固定，跨epoch递增且晚于前事件，epoch必须吻合reference reset；order在reset后归零",
            "stall_rules": "时间元数据单独保存；冻结counter跨stall比较架构trace；自由运行按各自bench时间独立精确校验",
            "validated_counts": csr_coverage["counter_checks"],
        },
        "random_seeds": list(RANDOM_SEEDS), "random_batches_per_seed": 2,
        "fixture_limits": {"text_bytes": TEXT_BYTES, "code_words": (TEXT_BYTES - 0x200) // 4,
                           "reference_event_limit": 2000, "sim_max_cycles_per_case": 100000,
                           "random_scratch_bytes": 64},
        "limitations": ["本阶段misa=0x40000100仅I，六Zicsr/MRET及WFI-as-NOP；A（含SC）仍为非法负例",
                        "mip固定0；IRQ/A/MMIO不在范围，未集成外部差分ISA模型或完整架构测试套件",
                        "覆盖率基于真实validated traces，不宣称穷尽操作数、路径或架构合规性",
                        "bench必须提供cycle/epoch/epoch_start_cycle；模型不观测RTL内部counter，不忽略动态CSR字段",
                        "运行时构建与RTL回归由外部main负责；本runner不构建，工具版本及assertion-enabled构建须外部提供",
                        "fetch fault允许无memory descriptor或故障PC上的FETCH descriptor"],
        "cases": runner.results, "passed": len(runner.results) - failed, "failed": failed, "exit_status": status,
    }
    text = json.dumps(results, indent=2, sort_keys=True) + "\n"
    # 报告仅写入独占的新运行目录，不跟随或覆盖BUILD_DIR中已有的固定文件。
    report_path = runner.run_dir / "results.json"
    with report_path.open("x") as report:
        report.write(text)
    print(json.dumps({"results": str(report_path), "run_directory": str(runner.run_dir),
                      "cases": [{"name": item["name"], "status": item["status"], "error": item.get("error")}
                                for item in runner.results],
                       "coverage": coverage, "csr_coverage": csr_coverage,
                       "counter_timing_checks": results["counter_timing_checks"],
                       "suite": results["suite"], "fixture_version": results["fixture_version"],
                       "passed": results["passed"], "failed": failed, "exit_status": status}, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
