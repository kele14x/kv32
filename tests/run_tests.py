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
from dataclasses import dataclass, replace


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import kv32_platform_config as platform_config  # noqa: E402
import kv32_provenance as provenance  # noqa: E402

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
ATOMIC_OPS = {"LR.W": 2, "SC.W": 3, "AMOSWAP.W": 1, "AMOADD.W": 0,
              "AMOXOR.W": 4, "AMOAND.W": 12, "AMOOR.W": 8, "AMOMIN.W": 16,
              "AMOMAX.W": 20, "AMOMINU.W": 24, "AMOMAXU.W": 28}
REQUIRED_ATOMIC = ("LR.W", "SC.W", "AMOSWAP.W", "AMOADD.W", "AMOXOR.W", "AMOAND.W",
                   "AMOOR.W", "AMOMIN.W", "AMOMAX.W", "AMOMINU.W", "AMOMAXU.W")
if len(REQUIRED_ATOMIC) != 11 or set(REQUIRED_ATOMIC) != ATOMIC_OPS.keys():
    raise AssertionError("atomic encodings must match the independent eleven-mnemonic requirement")
REQUIRED_ATOMIC_CASES = frozenset("""
    atomic_success_zero atomic_success_stalled atomic_no_lr_zero atomic_no_lr_stalled
    atomic_wrong_address_zero atomic_second_sc_zero atomic_two_lr_zero atomic_replacement_zero
    atomic_sc_rd0_zero atomic_sc_fail_rd0_zero atomic_lr_rd0_zero atomic_same_value_zero
    atomic_overlap_byte_zero atomic_overlap_half_zero atomic_overlap_word_zero
    atomic_overlap_amo_zero atomic_nonoverlap_store_zero atomic_nonoverlap_amo_zero
    atomic_fetch_load_preserve_zero atomic_fetch_load_preserve_stalled
    atomic_trap_loss_zero atomic_illegal_loss_zero atomic_mret_loss_zero atomic_handler_lr_zero
    atomic_retry_zero atomic_retry_stalled atomic_counters_zero atomic_counters_stalled
    atomic_live_counters_zero atomic_live_counters_stalled atomic_last_word_zero
    atomic_fault_lr_read_zero atomic_fault_lr_read_stalled atomic_fault_amo_read_zero
    atomic_fault_amo_read_stalled atomic_fault_amo_write_zero atomic_fault_amo_write_stalled
    atomic_fault_sc_write_zero atomic_fault_sc_write_stalled
    atomic_reset_reservation_zero atomic_reset_reservation_stalled
    atomic_reset_amo_write_zero atomic_reset_amo_write_stalled
    atomic_irq_between atomic_irq_read_wait atomic_irq_gap atomic_irq_write_wait
    atomic_irq_sync_read atomic_irq_sync_write
    atomic_sc_misaligned_ram atomic_sc_misaligned_unmapped atomic_sc_unmapped
    atomic_sc_below_ram atomic_sc_top atomic_lr_misaligned_ram atomic_amo_misaligned_ram
    atomic_mmio_lr atomic_mmio_sc atomic_mmio_amo
    atomic_illegal_width_0 atomic_illegal_width_1 atomic_illegal_width_3
    atomic_illegal_width_4 atomic_illegal_width_5 atomic_illegal_width_6 atomic_illegal_width_7
    atomic_illegal_funct5_5 atomic_illegal_lr_rs2_1 atomic_illegal_lr_rs2_31
    atomic_random_0_zero atomic_random_0_stalled atomic_random_50_zero atomic_random_50_stalled
    atomic_random_12648430_zero atomic_random_12648430_stalled
    atomic_aliases_0_zero atomic_aliases_0_stalled atomic_two_lr_same_zero atomic_two_lr_same_stalled
    atomic_wrong_address_stalled atomic_second_sc_stalled atomic_two_lr_stalled atomic_replacement_stalled
    atomic_sc_rd0_stalled atomic_sc_fail_rd0_stalled atomic_lr_rd0_stalled atomic_same_value_stalled
    atomic_overlap_byte_stalled atomic_overlap_half_stalled atomic_overlap_word_stalled
    atomic_overlap_amo_stalled atomic_nonoverlap_store_stalled atomic_nonoverlap_amo_stalled
    atomic_trap_loss_stalled atomic_illegal_loss_stalled atomic_mret_loss_stalled atomic_handler_lr_stalled
    atomic_failed_sc_fault_armed_zero atomic_failed_sc_fault_armed_stalled
    atomic_sc_same_value_zero atomic_sc_same_value_stalled atomic_amo_same_value_zero atomic_amo_same_value_stalled
    atomic_overlap_byte_lane0_zero atomic_overlap_byte_lane1_zero atomic_overlap_byte_lane2_zero
    atomic_overlap_half_lane0_zero
    atomic_fault_lr_read_rd0_zero atomic_fault_lr_read_rd1_zero atomic_fault_lr_read_rd2_zero
    atomic_fault_amo_read_rd0_zero atomic_fault_amo_read_rd1_zero atomic_fault_amo_read_rd2_zero
    atomic_fault_amo_write_rd0_zero atomic_fault_amo_write_rd1_zero atomic_fault_amo_write_rd2_zero
    atomic_fault_sc_write_rd0_zero atomic_fault_sc_write_rd1_zero atomic_fault_sc_write_rd2_zero
""".split())
REQUIRED_FAULT_RESERVATION_CASES = frozenset("""
    atomic_fault_lr_read_zero atomic_fault_lr_read_stalled
    atomic_fault_amo_read_zero atomic_fault_amo_read_stalled
    atomic_fault_amo_write_zero atomic_fault_amo_write_stalled
""".split())
if not REQUIRED_FAULT_RESERVATION_CASES <= REQUIRED_ATOMIC_CASES:
    raise AssertionError("fault-entry reservation probes must remain fixed atomic coverage gates")
BASELINE_ATOMIC_ILLEGAL = {"lr": 0x100030AF, "malformed_lr": 0x101020AF,
                           "sc": 0x180010AF, "amoadd": 0x280020AF}
# Coverage gates are independent of encoder/oracle tables; deleting an operation must not shrink the 40-instruction RV32I requirement.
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
                      0x310, *range(0xF11, 0xF16)))
CSR_COUNTERS = {0xB00: (0xB00, 0), 0xB80: (0xB00, 1), 0xB02: (0xB02, 0), 0xB82: (0xB02, 1)}
CSR_ADDRESSES = frozenset((0x300, 0x301, 0x304, 0x305, 0x320, 0x340, 0x341, 0x342, 0x343, 0x344)) | CSR_ZERO | CSR_COUNTERS.keys()
BUS_TIMING_KEYS = {"fetch_accept_cycle", "mem_accept_cycle", "mem_complete_cycle",
                   "mem_write_accept_cycle", "mem_write_complete_cycle"}
TIMING_KEYS = {"cycle", "epoch", "epoch_start_cycle"} | BUS_TIMING_KEYS
M2_TIMING_KEYS = TIMING_KEYS | {"ex_accept_cycle", "mem_present_cycle"}
BUS_COUNTERS = ("accepted_requests", "completed_responses", "cancelled_requests",
                "faulted_requests", "error_responses")
RESET_DATA_KEYS = ("data_accepted", "data_completed", "data_errors")
REQUIRED_IRQ_CAUSES = (0x8000000B, 0x80000003, 0x80000007)
REQUIRED_PLATFORM_CASES = frozenset("""
    msip_mask mip_live timer_halves timer_rollover timer_compare timer_inhibit
    irq_software irq_masked irq_enable_mie irq_enable_mstatus irq_mret_retrap
    irq_timer irq_external irq_priority irq_ram_wait irq_sync_fault
    uart_string uart_backpressure uart_irq_wait platform_demo mip_all_sources
    irq_external_level irq_timer_future mmio_fault_isolation timer_write_carry uart_bad_busy
""".split())
BASELINE_CASES = 967
BASELINE_INVENTORY_SHA256 = "b85523b678927672883ff6c52d59bb55c80bf5d9f1557651a230a0c9db297632"
MASK64 = (1 << 64) - 1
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
        return 0x40000105
    if address == 0x300:
        return 0x1800 | (candidate & 0x88)
    if address == 0x304:
        return candidate & 0x888
    if address == 0x305:
        return candidate & ~3
    if address == 0x341:
        return candidate & ~1
    if address == 0x320:
        return candidate & 5
    if address == 0x342:
        interrupt, code = candidate & 0x80000000, candidate & 0x7FFFFFFF
        allowed = (3, 7, 11) if interrupt else (0, 1, 2, 3, 4, 5, 6, 7, 11)
        return interrupt | (code if code in allowed else 3 if interrupt else 0)
    return candidate


def validate_timings(timings, initial_start=2, pipeline_version=1):
    keys = M2_TIMING_KEYS if pipeline_version == 2 else TIMING_KEYS
    previous = None
    for index, timing in enumerate(timings):
        check(set(timing) == keys, f"timing field set at event {index}")
        check(all(type(value) is int and 0 <= value < 1 << 64 for value in timing.values()),
              "invalid unsigned timing metadata")
        cycle, epoch, start = (timing[key] for key in ("cycle", "epoch", "epoch_start_cycle"))
        check(initial_start <= start < cycle and
              (start == initial_start if epoch == 0 else start > initial_start),
              "epoch_start_cycle must identify the last reset rising edge (initially --reset-cycles)")
        if previous is None:
            check(epoch in (0, 1), "first trace epoch is not reachable by the one-reset bench")
        else:
            check(cycle > previous["cycle"], "timing cycles must strictly increase")
            if epoch == previous["epoch"]:
                check(start == previous["epoch_start_cycle"], "epoch_start_cycle changed within an epoch")
            else:
                check(epoch == previous["epoch"] + 1 and start > previous["cycle"],
                      "reset epoch/start did not advance past the preceding event")
        for key in BUS_TIMING_KEYS:
            value = timing[key]
            check(value == 0 or start < value <= cycle, f"{key} outside event epoch/span")
        accept, complete = timing["mem_accept_cycle"], timing["mem_complete_cycle"]
        check((accept == complete == 0) or 0 < accept < complete <= cycle,
              "data response must follow its actual request acceptance")
        write_accept, write_complete = timing["mem_write_accept_cycle"], timing["mem_write_complete_cycle"]
        check((write_accept == write_complete == 0) or 0 < complete < write_accept < write_complete <= cycle,
              "second AMO write must follow a completed first data request")
        if pipeline_version == 2:
            ex, present = timing["ex_accept_cycle"], timing["mem_present_cycle"]
            fetch = timing["fetch_accept_cycle"]
            idle = previous["cycle"] if previous and previous["epoch"] == epoch else start
            check(idle < ex < cycle if ex else idle < cycle - 1,
                  "EX/CM acceptance or IRQ selection is not after the previous event/reset")
            check(fetch == 0 or 0 < fetch < ex, "associated fetch must precede EX/CM acceptance")
            check(ex < present <= accept and ex > 0 if accept else present == 0,
                  "external data presentation must follow EX/CM acceptance and precede or coincide with data acceptance")
        elif accept:
            check(0 < timing["fetch_accept_cycle"] < accept, "data request precedes instruction fetch")
        previous = timing


def check_m2_event_timing(event, timing):
    check((timing["ex_accept_cycle"] == 0) == (event["event_kind"] == 2),
          "EX/CM acceptance must exist for all instruction events, never for IRQ")
    if event["event_kind"] == 2:
        check(all(timing[key] == 0 for key in BUS_TIMING_KEYS), "IRQ must not carry instruction bus timing")
    final = timing["mem_write_complete_cycle"] or timing["mem_complete_cycle"]
    if final:
        check(event["event_kind"] in (0, 1) and timing["cycle"] == final + event["event_kind"],
              "final data response must retire on its edge or trap on the following edge")


def eligible_irq(bank, peripheral, first, last):
    if bank.values[0x300] & 8 and bank.values[0x304] & 0x888:
        for edge in range(first, last + 1):
            pending = peripheral.pending(edge) & bank.values[0x304]
            for cause in REQUIRED_IRQ_CAUSES:
                if pending & (1 << (cause & 31)):
                    return edge, cause, pending
    return None


class PlatformModel:
    def __init__(self, cfg, epoch_start=2, irq_start=None, irq_end=None):
        check((irq_start is None and irq_end is None) or
              (type(irq_start) is int and type(irq_end) is int and 0 < irq_start < irq_end),
              "external IRQ endpoints must be configured together with 0 < start < end")
        self.cfg = cfg
        self.clock, self.time = epoch_start, 0
        self.compare, self.msip = MASK64, 0
        self.irq_start, self.irq_end = irq_start, irq_end
        self.busy_end = epoch_start
        self.tx_bytes, self.frames = [], []
        self.observed = set()
        self.busy_reads = 0
        self.backpressure = 0

    def pretime(self, edge):
        check(type(edge) is int and edge > self.clock, "mtime reads require an actual edge later than the anchor")
        return (self.time + edge - self.clock - 1) & MASK64

    def pending(self, edge):
        timer = self.pretime(edge) >= self.compare
        external = self.irq_start is not None and self.irq_start <= edge < self.irq_end
        return (int(external) << 11) | (int(timer) << 7) | (self.msip << 3)

    def register(self, address):
        cfg = self.cfg
        return {cfg.msip_addr: "msip", cfg.mtime_addr: "mtime_lo", cfg.mtime_addr + 4: "mtime_hi",
                cfg.mtimecmp_addr: "mtimecmp_lo", cfg.mtimecmp_addr + 4: "mtimecmp_hi",
                cfg.uart_tx_addr: "uart_tx", cfg.uart_status_addr: "uart_status"}.get(address)

    def permits(self, kind, address, width):
        name = self.register(address)
        if kind not in ("load", "store"):
            return False
        if name == "uart_tx":
            return kind == "store" and width in (1, 4)
        if name == "uart_status":
            return kind == "load" and width == 4
        return name is not None and width == 4

    def transfer(self, kind, address, width, value, timing):
        require_timing(timing is not None, "live MMIO accesses require actual MON acceptance/completion timing")
        accept, complete = timing["mem_accept_cycle"], timing["mem_complete_cycle"]
        check(self.clock < accept < complete <= timing["cycle"], "invalid MMIO request/completion edges")
        check(self.permits(kind, address, width), "oracle must not allow illegal MMIO accesses onto the bus")
        name = self.register(address)
        self.observed.add(name + ("_write" if kind == "store" else "_read"))
        if kind == "load":
            if name == "msip":
                return self.msip
            if name.startswith("mtimecmp"):
                return (self.compare >> (32 if name.endswith("hi") else 0)) & MASK
            if name.startswith("mtime"):
                return (self.pretime(accept) >> (32 if name.endswith("hi") else 0)) & MASK
            ready = int(accept > self.busy_end)
            self.busy_reads += 1 - ready
            return ready
        if name == "msip":
            self.msip = value & 1
        elif name.startswith("mtime"):
            shift = 32 if name.endswith("hi") else 0
            old = self.compare if name.startswith("mtimecmp") else self.pretime(complete)
            updated = (old & ~(MASK << shift)) | ((value & MASK) << shift)
            if name.startswith("mtimecmp"):
                self.compare = updated
            else:
                self.time, self.clock = updated, complete
        else:
            check(accept > self.busy_end, "TXDATA incorrectly accepted while UART was busy")
            during_busy = (timing["mem_present_cycle"] <= self.busy_end if "mem_present_cycle" in timing
                           else timing["fetch_accept_cycle"] < self.busy_end)
            if self.frames and during_busy and accept == self.busy_end + 1:
                self.backpressure += 1
            self.busy_end = complete + 10 * self.cfg.uart_div
            self.tx_bytes.append(value & 255)
            self.frames.append({"start": complete, "data0": complete + self.cfg.uart_div,
                                "stop": complete + 9 * self.cfg.uart_div, "end": self.busy_end,
                                "byte": value & 255})
        return 0


class CSRBank:
    def __init__(self, cfg, checks):
        self.values = {address: 0 for address in CSR_ADDRESSES}
        self.values.update({0x300: 0x1800, 0x301: 0x40000105, 0x305: cfg.mtvec_reset})
        self.counters = {0xB00: [0, 0], 0xB02: [0, 0]}
        self.previous_cycle = None
        self.edge_inhibit = 0
        self.written = set()
        self.checks = checks

    def increment(self, address, amount):
        low, high = self.counters[address]
        if amount is None or low is None:
            # Precomputation without bench timing retains unknowns; never fill them with RTL reads or claim validation.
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
            # From the previous event/reset post-edge state to this event's pre-edge state, excluding the current edge.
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
            require_timing(value is not None, "live mcycle read/RMW requires bench cycle/epoch_start_cycle; no sampled RTL values allowed")
            self.checks["mcycle_reads" if counter == 0xB00 else "minstret_reads"] += 1
            return value
        return self.values[address]

    def write(self, address, candidate):
        if address == 0x344:
            return self.values[0x344]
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


class TimingRequired(AssertionError):
    pass


def require_timing(condition, message):
    if not condition:
        raise TimingRequired(message)


def signed(value, bits):
    value &= (1 << bits) - 1
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


@dataclass(frozen=True)
class Config:
    ram_base: int
    ram_bytes: int
    reset_pc: int
    mtvec_reset: int
    test_tohost: int
    clock_hz: int
    msip_addr: int
    mtimecmp_addr: int
    mtime_addr: int
    uart_tx_addr: int
    uart_status_addr: int
    uart_div: int

    @classmethod
    def load(cls, path=None):
        # Share platform/harness validation with configure.py so regression accepts configurations that build successfully.
        values = platform_config.load_validated(path or platform_config.DEFAULT_PATH, harness=True)
        check(set(values) == set(cls.__dataclass_fields__), "Config fields differ from shared configuration keys")
        return cls(**values)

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


def atomic_instruction(name, rd, rs1, rs2=0, aqrl=0):
    check(name in ATOMIC_OPS and all(0 <= value < 32 for value in (rd, rs1, rs2)) and
          0 <= aqrl < 4 and (name != "LR.W" or rs2 == 0), "invalid atomic operand")
    return (ATOMIC_OPS[name] << 27) | (aqrl << 25) | (rs2 << 20) | (rs1 << 15) | 0x202F | (rd << 7)


def atomic_decode(insn):
    if insn & 0x707F != 0x202F:
        return None
    operation = {0: "AMOADD.W", 1: "AMOSWAP.W", 2: "LR.W", 3: "SC.W", 4: "AMOXOR.W",
                 8: "AMOOR.W", 12: "AMOAND.W", 16: "AMOMIN.W", 20: "AMOMAX.W",
                 24: "AMOMINU.W", 28: "AMOMAXU.W"}.get(insn >> 27)
    return None if operation == "LR.W" and (insn >> 20) & 31 else operation


def amo_value(name, old, source):
    old, source = old & MASK, source & MASK
    if name == "AMOSWAP.W":
        value = source
    elif name == "AMOADD.W":
        value = old + source
    elif name == "AMOXOR.W":
        value = old ^ source
    elif name == "AMOAND.W":
        value = old & source
    elif name == "AMOOR.W":
        value = old | source
    elif name == "AMOMIN.W":
        value = old if signed(old, 32) < signed(source, 32) else source
    elif name == "AMOMAX.W":
        value = old if signed(old, 32) > signed(source, 32) else source
    elif name == "AMOMINU.W":
        value = min(old, source)
    elif name == "AMOMAXU.W":
        value = max(old, source)
    else:
        raise AssertionError("not an AMO: " + name)
    return value & MASK


class ReservationModel:
    def __init__(self):
        self.word = None

    def clear(self):
        self.word = None

    def reserve(self, address):
        check(address & 3 == 0, "unaligned reservation")
        self.word = address

    def consume(self, address):
        success = self.word is not None and self.word == address
        self.clear()
        return success

    def written(self, address, width):
        if self.word is not None and address < self.word + 4 and self.word < address + width:
            self.clear()


def mnemonic(insn):
    opcode, funct3, funct7 = insn & 127, (insn >> 12) & 7, insn >> 25
    fixed = {0x00000073: "ECALL", 0x00100073: "EBREAK", 0x10500073: "WFI", 0x30200073: "MRET"}
    if opcode == 0x2F:
        return atomic_decode(insn)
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


def decompress(insn):
    def bits(high, low):
        return (insn >> low) & ((1 << (high - low + 1)) - 1)

    quadrant, funct3 = insn & 3, bits(15, 13)
    rd, rs2 = bits(11, 7), bits(6, 2)
    rs1p, rs2p = 8 + bits(9, 7), 8 + bits(4, 2)
    immediate = signed((bits(12, 12) << 5) | rs2, 6)
    if quadrant == 0:
        if funct3 == 0:
            value = (bits(10, 7) << 6) | (bits(12, 11) << 4) | (bits(5, 5) << 3) | (bits(6, 6) << 2)
            return addi(rs2p, 2, value) if value else 0
        value = (bits(5, 5) << 6) | (bits(12, 10) << 3) | (bits(6, 6) << 2)
        if funct3 == 2:
            return lw(rs2p, rs1p, value)
        if funct3 == 6:
            return sw(rs2p, rs1p, value)
    elif quadrant == 1:
        if funct3 == 0:
            return addi(rd, rd, immediate)
        if funct3 == 2:
            return addi(rd, 0, immediate)
        if funct3 == 3:
            if rd == 2:
                value = signed((bits(12, 12) << 9) | (bits(4, 3) << 7) | (bits(5, 5) << 6) |
                               (bits(2, 2) << 5) | (bits(6, 6) << 4), 10)
                return addi(2, 2, value) if value else 0
            return ((immediate & 0xfffff) << 12) | (rd << 7) | 0x37 if immediate else 0
        if funct3 in (1, 5):
            value = signed((bits(12, 12) << 11) | (bits(8, 8) << 10) | (bits(10, 9) << 8) |
                           (bits(6, 6) << 7) | (bits(7, 7) << 6) | (bits(2, 2) << 5) |
                           (bits(11, 11) << 4) | (bits(5, 3) << 1), 12)
            return jal(1 if funct3 == 1 else 0, value)
        if funct3 in (6, 7):
            value = signed((bits(12, 12) << 8) | (bits(6, 5) << 6) | (bits(2, 2) << 5) |
                           (bits(11, 10) << 3) | (bits(4, 3) << 1), 9)
            return branch(rs1p, 0, value, funct3 == 7)
        if funct3 == 4:
            sub = bits(11, 10)
            if sub == 2:
                return alu_immediate("ANDI", rs1p, rs1p, immediate)
            if bits(12, 12):
                return 0
            if sub < 2:
                return alu_immediate("SRAI" if sub else "SRLI", rs1p, rs1p, rs2)
            return alu_register(("SUB", "XOR", "OR", "AND")[bits(6, 5)], rs1p, rs1p, rs2p)
    elif quadrant == 2:
        if funct3 == 0:
            return 0 if bits(12, 12) else alu_immediate("SLLI", rd, rd, rs2)
        if funct3 == 2:
            value = (bits(3, 2) << 6) | (bits(12, 12) << 5) | (bits(6, 4) << 2)
            return lw(rd, 2, value) if rd else 0
        if funct3 == 6:
            value = (bits(8, 7) << 6) | (bits(12, 9) << 2)
            return sw(rs2, 2, value)
        if funct3 == 4:
            if not rs2:
                if bits(12, 12) and not rd:
                    return 0x00100073
                return jalr(bits(12, 12), rd) if rd else 0
            return reg_op(rd, rd if bits(12, 12) else 0, rs2)
    return 0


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


class MixedCode(Code):
    def __init__(self, address):
        super().__init__(address)
        self.data = bytearray()

    @property
    def pc(self):
        return self.address + len(self.data)

    def emit(self, instruction):
        pc = self.pc
        self.data.extend(struct.pack("<I", instruction & MASK))
        return pc

    def emit16(self, instruction):
        pc = self.pc
        self.data.extend(struct.pack("<H", instruction))
        return pc


@dataclass
class Fixture:
    elf: bytes
    ram: bytearray


def fixture(cfg, code, probe=None, initial=None, observe_regs=(), handler=None, extra_blocks=(), *, ram_end_halfword=None):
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
        check(block.address % 2 == 0 and offset >= 0 and block.pc <= cfg.ram_base + len(text),
              "fixture text overflow/unaligned block")
        check(all(block.pc <= start or block.address >= end for start, end in spans),
              "fixture reset/handler/text/extra block overlap")
        spans.append((block.address, block.pc))
        contents = block.data if isinstance(block, MixedCode) else b"".join(struct.pack("<I", word) for word in block.words)
        text[offset:offset + len(contents)] = contents
    data = bytearray(0x900)
    for address, value in (initial or {}).items():
        offset = address - cfg.test_tohost
        check(0 <= offset <= len(data) - 4 and offset % 4 == 0, "fixture data outside file-backed RAM")
        struct.pack_into("<I", data, offset, value & MASK)
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    tail = b"" if ram_end_halfword is None else struct.pack("<H", ram_end_halfword)
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 243, 1, cfg.reset_pc, 52, 0,
                         int(bool(tail) or isinstance(code, MixedCode) or isinstance(handler, MixedCode)),
                         52, 32, 2 + bool(tail), 0, 0, 0)
    text_offset = 0x100
    data_offset = text_offset + len(text)
    tail_address = cfg.ram_base + cfg.ram_bytes - len(tail)
    data_memsz = min(0x1000, tail_address - cfg.test_tohost)
    phdrs = (struct.pack("<IIIIIIII", 1, text_offset, cfg.ram_base, cfg.ram_base, len(text), len(text), 5, 4) +
             struct.pack("<IIIIIIII", 1, data_offset, cfg.test_tohost, cfg.test_tohost, len(data), data_memsz, 6, 4))
    if tail:
        phdrs += struct.pack("<IIIIIIII", 1, data_offset + len(data), tail_address, tail_address, 2, 2, 5, 2)
    elf = header + phdrs + bytes(text_offset - len(header) - len(phdrs)) + text + data + tail
    ram = bytearray(cfg.ram_bytes)
    ram[:len(text)] = text
    ram[0x1000:0x1000 + len(data)] = data
    if tail:
        ram[-2:] = tail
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
    platform_checks: dict


def reference(cfg, image, fault=None, fault_addr=None, reset_after=None, event_limit=2000, prefix=False,
              timings=None, irq_start=None, irq_end=None, reset_at=None, initial_epoch_start=2, pipeline_version=1):
    # M1 uses the sequential (events, accepted, completed) cut, including fetches.
    # M2 uses an architectural event cut and replays only the possible unretired data
    # prefix of the next instruction. Its fetches below are logical reads, not bus predictions.
    m2 = pipeline_version == 2
    partial = None
    ram = bytearray(image.ram)
    events = []
    requests = []
    counts = {key: 0 for key in (
        "retirements", "exceptions", "interrupts", "accepted_requests", "completed_responses",
        "successful_stores", "resets", "cancelled_requests", "faulted_requests", "error_responses",
        "outstanding_requests", "tohost_value")}
    registers = [0] * 32
    reservation = ReservationModel()
    pc, order, epoch = cfg.reset_pc, 0, 0
    counter_checks = {key: 0 for key in ("timed_events", "mcycle_reads", "minstret_reads", "counter_writes")}
    bank = CSRBank(cfg, counter_checks)
    peripheral = PlatformModel(cfg, initial_epoch_start, irq_start=irq_start, irq_end=irq_end)
    epoch_start = initial_epoch_start
    irq_boundaries = []
    preempted = []
    prior_tx, prior_frames = [], []
    if timings is not None:
        validate_timings(timings, initial_epoch_start, pipeline_version)
    check(not m2 or reset_after is None, "M2 reset requires an observed architectural cut")
    if reset_at is not None:
        check(reset_after is None, "reset_after and reset_at are mutually exclusive")
        check(reset_at["accepted"] in (reset_at["completed"], reset_at["completed"] + 1),
              "at most one request may be outstanding at the reset point")

    def result(outcome):
        if timings is not None:
            check(len(events) == len(timings), "reference event count differs from bench timing count")
        details = {"observed": sorted(peripheral.observed), "tx_bytes": peripheral.tx_bytes,
                   "frames": peripheral.frames, "busy_reads": peripheral.busy_reads,
                   "backpressure": peripheral.backpressure, "irq_boundaries": irq_boundaries,
                   "all_tx_bytes": prior_tx + peripheral.tx_bytes, "reset_epoch_frames": prior_frames,
                   "irq_preempted_by_reset": bool(preempted)}
        return Reference(events, requests, counts, outcome, counter_checks, details)

    def read(address):
        return struct.unpack_from("<I", ram, address - cfg.ram_base)[0]

    def at_reset_point():
        return (not m2 and reset_at is not None and counts["resets"] == 0 and
                (len(events), counts["accepted_requests"], counts["completed_responses"]) ==
                (reset_at["events"], reset_at["accepted"], reset_at["completed"]))

    def data_position():
        return tuple(counts[key] for key in ("accepted_requests", "completed_responses", "error_responses"))

    def finish_m2_reset(awaiting_trap=False):
        check(data_position() == partial, f"unretired data at reset: modeled {data_position()} != observed {partial}")
        check((reset_at["state"] == "response_to_event") == awaiting_trap,
              "reset response-to-event state must identify precisely a completed data error awaiting Trap")
        counts["resets"] += 1
        raise ResetEpoch()

    def restart_epoch():
        nonlocal registers, pc, order, epoch, bank, epoch_start, peripheral
        reservation.clear()
        prior_tx.extend(peripheral.tx_bytes)
        prior_frames.extend(peripheral.frames)
        registers = [0] * 32
        pc, order, epoch = cfg.reset_pc, 0, epoch + 1
        bank = CSRBank(cfg, counter_checks)
        upcoming = timings[len(events)] if timings is not None and len(events) < len(timings) else None
        epoch_start = upcoming["epoch_start_cycle"] if upcoming is not None else 2
        peripheral = PlatformModel(cfg, epoch_start, irq_start, irq_end)

    def bus(kind, address, instruction_pc, value=0, final=True):
        injected = cfg.contains(address, 1) and fault == kind and (fault_addr is None or fault_addr == address)
        if m2 and kind == "fetch":
            requests.append({"kind": kind, "addr": address, "pc": instruction_pc, "value": value,
                             "cancelled": False, "error": injected})
            return injected
        if partial is not None and counts["accepted_requests"] == partial[0]:
            finish_m2_reset()  # A successful AMO read, but no external acceptance of its write.
        if at_reset_point():
            # Reset before request acceptance: count neither acceptance nor cancellation.
            counts["resets"] += 1
            raise ResetEpoch()
        counts["accepted_requests"] += 1
        counts["faulted_requests"] += int(injected)
        cancelled = ((counts["resets"] == 0 and counts["accepted_requests"] == reset_after) or at_reset_point() or
                     (partial is not None and counts["completed_responses"] == partial[1]))
        requests.append({"kind": kind, "addr": address, "pc": instruction_pc, "value": value,
                         "cancelled": cancelled, "error": injected})
        if cancelled:
            counts["cancelled_requests"] += 1
            if partial is not None:
                finish_m2_reset()
            counts["resets"] += 1
            raise ResetEpoch()
        counts["completed_responses"] += 1
        counts["error_responses"] += int(injected)
        if partial is not None:
            if injected:
                finish_m2_reset(awaiting_trap=True)
            check(not final, "successful final data response at reset has no corresponding retirement")
        return injected

    while len(events) < event_limit:
        event = {"event_" + key: 0 for key in EVENT_FIELDS}
        event.update(epoch=epoch, event_valid=1, event_order=order, event_pc_before=pc)
        next_pc = (pc + 4) & MASK
        rd_value = None
        tohost_store = False
        prepared = False
        fetched = data_requested = write_requested = False
        timing = timings[len(events)] if timings is not None and len(events) < len(timings) else None
        at_cut = reset_at is not None and counts["resets"] == 0 and len(events) == reset_at["events"]
        if at_cut:
            timing = reset_at["timing"]  # Partial timing for an instruction interrupted by reset, producing no event
        boundary = (bank.previous_cycle if bank.previous_cycle is not None else epoch_start) + 1

        def prepare_edge():
            nonlocal prepared
            if not prepared:
                check(timings is None or timing is not None, "missing bench timing for reference event")
                bank.begin(timing, epoch)
                prepared = True

        try:
            if m2 and at_cut:
                partial = tuple(reset_at[key] for key in RESET_DATA_KEYS)
                check(all(actual >= seen for actual, seen in zip(partial, data_position())),
                      "reset data totals omit architecturally accounted phases")
                if partial == data_position():
                    # The first post-event edge is definitely idle. Do not infer a later
                    # reset-preempted IRQ from an edge that may already have accepted EX.
                    if timing["cycle"] in (boundary, boundary + 1) and eligible_irq(bank, peripheral, boundary, boundary):
                        preempted.append(boundary)
                    finish_m2_reset()
                check(not eligible_irq(bank, peripheral, boundary, boundary),
                      "unretired data cannot precede IRQ selection on the first idle edge")
            else:
                if bank.values[0x300] & 8 and bank.values[0x304] & 0x888:
                    require_timing(timing is not None, "boundary prediction with IRQs enabled requires actual bench timing")
                last_idle = boundary
                if m2 and timing is not None:
                    last_idle = timing["ex_accept_cycle"] or timing["cycle"] - 1
                irq = eligible_irq(bank, peripheral, boundary, last_idle)
                if irq is not None:
                    selected, cause, pending = irq
                    if at_cut:
                        # M1 reset at or before the expected TRAP edge replaces the IRQ event.
                        check(at_reset_point() and timing["cycle"] <= selected + 1,
                              f"reset point inconsistent with IRQ boundary={selected}")
                        preempted.append(selected)
                        raise Trap(cause, 0)
                    check(timing["cycle"] == selected + 1 and (not m2 or timing["ex_accept_cycle"] == 0),
                          f"missing/delayed IRQ: selected={selected}, cause={cause:#x}, event={selected + 1}")
                    irq_boundaries.append({"boundary": selected, "cause": cause, "pc": pc, "pending": pending})
                    raise Trap(cause, 0)
                check(not m2 or timing is None or timing["ex_accept_cycle"] != 0,
                      "IRQ with no independently eligible interrupt during Commit idle")
            if not cfg.contains(pc, 2):
                raise Trap(1, pc)
            fetched = True
            if bus("fetch", pc, pc):
                raise Trap(1, pc)
            raw = struct.unpack_from("<H", ram, pc - cfg.ram_base)[0]
            length = 2
            if raw & 3 != 3:
                insn = decompress(raw)
            elif raw & 0x1f == 0x1f:
                insn = 0
            else:
                second = (pc + 2) & MASK
                if not cfg.contains(second, 2):
                    raise Trap(1, second)
                if bus("fetch", second, pc):
                    raise Trap(1, second)
                raw |= struct.unpack_from("<H", ram, second - cfg.ram_base)[0] << 16
                insn, length = raw, 4
            next_pc = (pc + length) & MASK
            event.update(event_insn_valid=1, event_insn=raw)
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
                # Match decode: latch the GPR source first; illegal accesses retain the source trace,
                # but must not read/write the CSR bank or produce explicit CSR or destination-register effects.
                source = rs1 if funct3 & 4 else registers[rs1]
                if not funct3 & 4:
                    event.update(event_rs1_addr=rs1, event_rs1_data=source)
                if address not in CSR_ADDRESSES or (address >> 10 == 3 and write_intent):
                    raise Trap(2, 0)
                prepare_edge()
                if address == 0x344:
                    require_timing(timing is not None, "CSR mip accesses require actual COMMIT pre-edge timing")
                    bank.values[0x344] = peripheral.pending(timing["cycle"])
                old = bank.read(address) if read_intent else 0
                event.update(event_csr_valid=1, event_csr_addr=address, event_csr_read=int(read_intent),
                             event_csr_rdata=old, event_csr_write=int(write_intent))
                if write_intent:
                    candidate = source if funct3 & 3 == 1 else old | source if funct3 & 3 == 2 else old & ~source
                    event["event_csr_wdata"] = bank.write(address, candidate)
                if read_intent:
                    rd_value = old
            if op in (0x67, 0x63, 0x13, 0x33, 0x03, 0x23, 0x2F):
                event.update(event_rs1_addr=rs1, event_rs1_data=registers[rs1])
            if op in (0x63, 0x33, 0x23) or (op == 0x2F and name != "LR.W"):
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
                    if target & 1:
                        raise Trap(0, target)
                    next_pc = target
                if op != 0x63:
                    rd_value = (pc + length) & MASK
            elif op == 0x2F:
                address, source = registers[rs1], registers[rs2]
                is_lr, is_sc = name == "LR.W", name == "SC.W"
                event.update(event_mem_valid=1, event_mem_kind=3 if is_lr else 4 if is_sc else 5,
                             event_mem_addr=address)
                if address & 3:
                    raise Trap(4 if is_lr else 6, address)
                if not cfg.contains(address, 4):
                    raise Trap(5 if is_lr else 7, address)
                if is_sc and not reservation.consume(address):
                    rd_value = 1
                else:
                    data_requested = True
                    if bus("store" if is_sc else "load", address, pc, source if is_sc else 0,
                           final=is_lr or is_sc):
                        raise Trap(5 if is_lr else 7, address)
                    old = read(address)
                    if is_lr:
                        rd_value = old
                        reservation.reserve(address)
                        event.update(event_mem_rmask=15, event_mem_rdata=old)
                    else:
                        replacement = source if is_sc else amo_value(name, old, source)
                        if not is_sc:
                            write_requested = True
                            if bus("store", address, pc, replacement):
                                raise Trap(7, address)
                        struct.pack_into("<I", ram, address - cfg.ram_base, replacement)
                        reservation.written(address, 4)
                        counts["successful_stores"] += 1
                        rd_value = 0 if is_sc else old
                        event.update(event_mem_wmask=15, event_mem_wdata=replacement)
                        if not is_sc:
                            event.update(event_mem_rmask=15, event_mem_rdata=old)
                        tohost_store = address == cfg.test_tohost and replacement != 0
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
                in_ram = cfg.contains(address, width)
                kind = "store" if store else "load"
                if not in_ram and not peripheral.permits(kind, address, width):
                    raise Trap(7 if store else 5, address)
                data_requested = True
                if bus(kind, address, pc, write_data):
                    raise Trap(7 if store else 5, address)
                offset = address - cfg.ram_base
                raw = 0 if in_ram else peripheral.transfer(kind, address, width, write_data, timing)
                if store:
                    if in_ram:
                        ram[offset:offset + width] = registers[rs2].to_bytes(4, "little")[:width]
                    counts["successful_stores"] += 1
                    reservation.written(address, width)
                    trace_data = write_data
                    if pipeline_version == 2:
                        trace_data &= ((1 << (8 * width)) - 1) << (8 * lane)
                    event.update(event_mem_wmask=lane_mask, event_mem_wdata=trace_data)
                    tohost_store = in_ram and address & ~3 == cfg.test_tohost and read(cfg.test_tohost) != 0
                else:
                    if in_ram:
                        raw = int.from_bytes(ram[offset:offset + width], "little")
                    rd_value = signed(raw, 8 * width) if LOADS[name][2] else raw
                    event.update(event_mem_rmask=lane_mask, event_mem_rdata=raw << (8 * lane))
            elif insn == 0x00000073:
                raise Trap(11, 0)
            elif insn == 0x00100073:
                raise Trap(3, 0)
            elif insn == 0x30200073:
                reservation.clear()
                next_pc = bank.values[0x341]
                bank.values[0x300] = 0x1880 | ((bank.values[0x300] & 0x80) >> 4)
            if rd_value is not None and rd != 0:
                registers[rd] = rd_value & MASK
                event.update(event_rd_write=1, event_rd_addr=rd, event_rd_data=registers[rd])
            counts["retirements"] += 1
        except ResetEpoch:
            partial = None
            restart_epoch()
            continue
        except Trap as trap:
            check(partial is None, "unretired data at reset does not match the next decoded instruction")
            reservation.clear()
            is_irq = bool(trap.cause & 0x80000000)
            counts["interrupts" if is_irq else "exceptions"] += 1
            bank.values.update({0x341: pc, 0x342: trap.cause, 0x343: trap.tval,
                                0x300: 0x1800 | ((bank.values[0x300] & 8) << 4)})
            next_pc = bank.values[0x305]
            event.update(event_kind=2 if is_irq else 1, event_trap_cause=trap.cause, event_trap_tval=trap.tval)
        check(partial is None, "reset data prefix did not match any incomplete phase of the next instruction")
        if at_reset_point():
            # M1 reset after the final response but before COMMIT/TRAP preserves successful RAM writes;
            # the instruction neither retires nor traps, and reset clears all other architectural state.
            kind = ("retirements", "exceptions", "interrupts")[event["event_kind"]]
            counts[kind] -= 1
            counts["resets"] += 1
            restart_epoch()
            continue
        prepare_edge()
        if timing is not None:
            fetch_edge = timing["fetch_accept_cycle"]
            first = epoch_start if m2 else boundary
            last = timing["ex_accept_cycle"] if m2 else timing["cycle"]
            check((first < fetch_edge < last) if fetched else fetch_edge == 0,
                  f"event {len(events)} associated fetch timing differs from independent fetch/PMA prediction")
            if m2:
                check_m2_event_timing(event, timing)
            check(bool(timing["mem_accept_cycle"]) == data_requested,
                  f"event {len(events)} data request timing differs from independent decode/PMA prediction")
            check(bool(timing["mem_write_accept_cycle"]) == write_requested,
                  f"event {len(events)} second AMO write differs from independent phase prediction")
            if event["event_kind"] == 2:
                check(all(timing[key] == 0 for key in BUS_TIMING_KEYS), "IRQ must not carry any bus timing")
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
    # Fetch faults have no decoded memory operation: compare mem_* descriptors strictly under the unused-fields-are-zero rule (§10.1).
    check(len(actual) == len(expected), f"event count {len(actual)} != {len(expected)}")
    for index, (observed, wanted) in enumerate(zip(actual, expected)):
        for key, value in wanted.items():
            check(observed[key] == value,
                  f"event {index} pc={wanted['event_pc_before']:#010x} {key}: {observed[key]} != {value}")


def data_bus_counts(report):
    """Physical data totals from the independent core MON owner counters."""
    totals = {}
    for key in BUS_COUNTERS:
        fetch = report.get("fetch_" + key)
        check(type(fetch) is int and 0 <= fetch <= report[key], f"missing/invalid fetch_{key}")
        totals[key] = report[key] - fetch
    outstanding = totals["accepted_requests"] - totals["completed_responses"] - totals["cancelled_requests"]
    check(0 <= outstanding <= report["outstanding_requests"], "fetch/data outstanding conservation failed")
    totals["outstanding_requests"] = outstanding
    for group in (totals, {key: report["fetch_" + key] for key in BUS_COUNTERS} |
                  {"outstanding_requests": report["outstanding_requests"] - outstanding}):
        check(group["error_responses"] <= group["completed_responses"] and
              0 <= group["faulted_requests"] - group["error_responses"] <=
              group["cancelled_requests"] + group["outstanding_requests"], "fault/error response accounting failed")
    return totals


def compare_counts(report, expected):
    observed = report | data_bus_counts(report) if report.get("pipeline_version") == 2 else report
    for key, value in expected.items():
        check(observed[key] == value, f"summary {'data ' if key in BUS_COUNTERS and observed is not report else ''}"
              f"{key}: {observed[key]} != {value}")


def check_tohost_retirement(cfg, events, report):
    check(bool(events), "terminating simulation has no architectural events")
    last = events[-1]
    check(last["event_kind"] == 0 and last["event_mem_kind"] == 2 and last["event_mem_wmask"] == 15 and
          last["event_mem_addr"] == cfg.test_tohost and last["event_mem_wdata"] == report["tohost_value"],
          "simulator stopped before tohost store retired")


def read_trace(path, cycles, initial_start=2, pipeline_version=1):
    timing_keys = M2_TIMING_KEYS if pipeline_version == 2 else TIMING_KEYS
    events, timings = [], []
    last_cycle = 0
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        item = json.loads(line)
        check(set(item) == EVENT_KEYS | timing_keys, f"trace field set at line {line_number} for pipeline v{pipeline_version}")
        for key, value in item.items():
            check(type(value) is int and value >= 0, f"nonnumeric/negative trace field {key}")
            bits = 64 if key in timing_keys or key == "event_order" else 32
            check(value < 1 << bits, f"trace field overflow {key}")
        for key in ("valid", "insn_valid", "rd_write", "mem_valid", "csr_valid", "csr_read", "csr_write"):
            check(item["event_" + key] <= 1, f"invalid trace flag {key}")
        for key in ("rs1_addr", "rs2_addr", "rd_addr"):
            check(item["event_" + key] < 32, f"invalid register field {key}")
        check(item["event_mem_kind"] < 8 and item["event_csr_addr"] < 4096, "invalid trace selector")
        check(item["event_mem_rmask"] < 16 and item["event_mem_wmask"] < 16, "invalid memory masks")
        check(item["event_valid"] == 1 and item["event_kind"] in (0, 1, 2), "invalid event")
        check(last_cycle < item["cycle"] <= cycles, "trace cycles are not strictly increasing/in summary span")
        timing = {key: item[key] for key in timing_keys}
        if pipeline_version == 2:
            check_m2_event_timing(item, timing)
        timings.append(timing)
        last_cycle = item["cycle"]
        for key in timing_keys - {"epoch"}:
            item.pop(key)
        previous = events[-1] if events else None
        expected_order = previous["event_order"] + 1 if previous and previous["epoch"] == item["epoch"] else 0
        check(item["event_order"] == expected_order, "event_order is not contiguous within reset epoch")
        if expected_order:
            check(item["event_pc_before"] == previous["event_pc_after"], "architectural PC discontinuity in trace")
        events.append(item)
    validate_timings(timings, initial_start, pipeline_version)
    return events, timings


def reset_cut(report, timings):
    point = report["reset_point"]
    check(type(point) is dict and report["resets"] == 1 and point["state"] in ROBUST_RESET_STATES,
          "missing or invalid reset point summary")
    for key in ("cycle", "events", "accepted", "completed", "epoch_start_cycle", *BUS_TIMING_KEYS):
        check(type(point.get(key)) is int and point[key] >= 0, f"missing/invalid reset point {key}")
    start, cycle = report["reset_cycles"], point["cycle"]
    check(start < cycle <= report["cycles"] and point["epoch_start_cycle"] == start,
          "reset point is outside epoch 0")
    before = [t for t in timings if t["epoch"] == 0]
    after = [t for t in timings if t["epoch"] == 1]
    check(point["events"] == len(before) and (not before or before[-1]["cycle"] < cycle) and
          (not after or after[0]["epoch_start_cycle"] == cycle + start - 1),
          "reset point does not delimit the trace epochs")
    check(point["accepted"] <= report["accepted_requests"] and point["completed"] <= report["completed_responses"] and
          point["accepted"] - point["completed"] in (0, 1), "reset point bus counts are inconsistent")
    if report["reset_at_cycle"] is not None:
        check(cycle == report["reset_at_cycle"], "reset-at-cycle fired on the wrong edge")
    else:
        check(point["accepted"] == report["reset_after_request"] and point["accepted"] == point["completed"] + 1,
              "reset-after-request did not interrupt the specified accepted request")
    timing = {key: point[key] for key in BUS_TIMING_KEYS}
    timing.update(cycle=cycle, epoch=0, epoch_start_cycle=start)
    if report.get("pipeline_version") == 2:
        totals = data_bus_counts(report)
        for key, total in zip(RESET_DATA_KEYS, ("accepted_requests", "completed_responses", "error_responses")):
            check(type(point.get(key)) is int and 0 <= point[key] <= totals[total], f"missing/invalid reset point {key}")
        accepted, completed, errors = (point[key] for key in RESET_DATA_KEYS)
        check(errors <= completed <= point["completed"] and accepted <= point["accepted"] and
              0 <= accepted - completed <= point["accepted"] - point["completed"] and
              accepted - completed == totals["cancelled_requests"], "reset data counts are inconsistent")
    return {**point, "timing": timing}


class Runner:
    def __init__(self, build, build_dir, cfg, timeout, random_seeds=(), firmware_elf=None):
        self.sim = build.sim
        self.build = build
        self.cfg = cfg
        self.timeout = timeout
        self.firmware_elf = firmware_elf or FIRMWARE_ELF
        self.pipeline_version = build.pipeline_version
        self.random_seeds = tuple(random_seeds)
        self.run_dir = Path(tempfile.mkdtemp(prefix="rv32ia-", dir=build_dir))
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
        invocation = None
        try:
            invocation = provenance.Invocation(command, self.build)
            completed = subprocess.run(command, env=invocation.env, capture_output=True, text=True,
                                       timeout=self.timeout, check=False)
            (directory / "stdout.txt").write_text(completed.stdout)
            (directory / "stderr.txt").write_text(completed.stderr)
            result["returncode"] = completed.returncode
            report = invocation.validate(completed.returncode)
            result["summary"] = report
            check(report.get("clock_hz") == self.cfg.clock_hz, "generated CLOCK_HZ differs from config")
            check(report.get("test_tohost") == self.cfg.test_tohost, "generated TEST_TOHOST differs from config")
            check(report.get("uart_div") == self.cfg.uart_div, "generated UART_DIV differs from config")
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
            check(type(report.get("reset_cycles")) is int and report["reset_cycles"] >= 2, "missing reset_cycles summary")
            version = self.pipeline_version  # Checked against the summary before consuming any trace.
            events, timings = read_trace(trace, report["cycles"], report["reset_cycles"], version)
            check(all(e["event_order"] != 0 or e["event_pc_before"] == self.cfg.reset_pc for e in events),
                  "first event of each epoch must start at RESET_PC")
            if version == 2:
                data_bus_counts(report)
                if report["resets"]:
                    reset_cut(report, timings)
                else:
                    check(report["reset_point"] is None, "reset point appeared without a runtime reset")
            check(report["retirements"] == sum(e["event_kind"] == 0 for e in events), "retirement accounting")
            check(report["exceptions"] == sum(e["event_kind"] == 1 for e in events), "exception accounting")
            check(report["interrupts"] == sum(e["event_kind"] == 2 for e in events), "interrupt accounting")
            for key in ("irq_start", "irq_end"):
                check(key in report and (report[key] is None or type(report[key]) is int), "missing IRQ configuration summary")
            check((report["irq_start"] is None and report["irq_end"] is None) or
                  (type(report["irq_start"]) is int and type(report["irq_end"]) is int and
                   0 < report["irq_start"] < report["irq_end"]), "invalid IRQ configuration summary")
            for key in ("uart_tx_bytes", "uart_decoded_bytes"):
                check(type(report.get(key)) is list and
                      all(type(byte) is int and 0 <= byte <= 255 for byte in report[key]), "missing UART byte array")
            for key in ("uart_frame_errors", "uart_aborted_frames", "uart_pending"):
                check(type(report.get(key)) in (int, bool) and report[key] >= 0, "missing UART status summary")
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
            if invocation is not None:
                result["invocation"] = invocation.evidence()
        return result, None, None

    def calibrate_data_reset(self, name, image, options, case_options, target):
        # Speculative fetch counts cannot be reconstructed from retirement JSONL. A
        # no-reset full trace locates the data acceptance edge; a second no-reset run
        # stopped on that edge measures its actual absolute physical request number.
        base = "calibration_" + name
        self.case(base, image, **case_options)
        check(self.results[-1]["status"] == "pass", "no-reset architectural calibration failed")
        kind, address = target
        phase = "event_mem_wmask" if kind == "store" else "event_mem_rmask"
        event, timing = next(((e, t) for e, t in zip(self.traces[base], self.timings[base])
                              if e["event_kind"] == 0 and e["event_mem_addr"] == address and e[phase]), (None, None))
        check(timing is not None, f"no calibrated {kind} at {address:#x}")
        edge = ((timing["mem_write_accept_cycle"] if kind == "store" else 0) or timing["mem_accept_cycle"])
        check(edge > 0, "calibrated data operation had no external acceptance")
        sliced = options.copy()
        sliced[sliced.index("--max-cycles") + 1] = str(edge)
        result, report, events = self.invoke(base + "_prefix", image.elf, sliced)
        try:
            check(report is not None and report["outcome"] == "timeout" and result["returncode"] == 3 and
                  report["cycles"] == edge and data_bus_counts(report)["outstanding_requests"] == 1,
                  "calibration did not stop with the targeted data request outstanding")
            check(events == self.traces[base][:event["event_order"]] and
                  self.timings[base + "_prefix"] == self.timings[base][:event["event_order"]],
                  "calibration prefix did not reproduce the no-reset run")
            result["status"] = "pass"
            return report["accepted_requests"], self.traces[base][:event["event_order"]], edge + 1
        except (AssertionError, KeyError, ValueError) as error:
            result["error"] = str(error)
            raise

    def case(self, name, image, seed=1, req=0, rsp=0, fault=None, fault_addr=None, reset_after=None,
             expected_outcome="pass", trap=None, same_as=None, irq_start=None, irq_end=None,
             uart_expected=(), irq_causes=None, platform_tag=None, require_busy=False,
             require_backpressure=False, wait_address=None, synchronous_first=False, atomic_window=None,
             cancelled_store=None, reset_target=None):
        options = ["--seed", str(seed), "--max-cycles", "100000", "--req-stall", str(req), "--rsp-stall", str(rsp)]
        if fault is not None:
            options += ["--fault", fault]
        if fault_addr is not None:
            options += ["--fault-addr", hex(fault_addr)]
        if irq_start is not None:
            options += ["--irq-start", str(irq_start)]
        if irq_end is not None:
            options += ["--irq-end", str(irq_end)]
        if cancelled_store is not None:
            reset_target = ("store", cancelled_store)
        calibration = None
        if reset_after is not None:
            if self.pipeline_version == 2 and reset_target is not None:
                try:
                    calibration = self.calibrate_data_reset(name, image, options, {
                        "seed": seed, "req": req, "rsp": rsp, "fault": fault, "fault_addr": fault_addr,
                        "irq_start": irq_start, "irq_end": irq_end, "uart_expected": uart_expected,
                    }, reset_target)
                    reset_after = calibration[0]
                except (AssertionError, KeyError, ValueError) as error:
                    self.results.append({"name": name, "status": "fail", "error": str(error)})
                    return
            options += ["--reset-after-request", str(reset_after)]
        result, report, events = self.invoke(name, image.elf, options)
        result["platform_tag"] = platform_tag
        if report is None:
            return
        try:
            m2 = self.pipeline_version == 2
            point = reset_cut(report, self.timings[name]) if m2 and reset_after is not None else None
            expected = reference(self.cfg, image, fault, fault_addr, None if m2 else reset_after,
                                 timings=self.timings[name], irq_start=irq_start, irq_end=irq_end,
                                 reset_at=point, pipeline_version=self.pipeline_version)
            check(expected.outcome == expected_outcome, "fixture oracle outcome differs from named expectation")
            if reset_target is not None:
                cancelled = [(r["kind"], r["addr"]) for r in expected.requests if r["cancelled"]]
                check(cancelled == [reset_target], "reset did not cancel the intended data request")
            if calibration is not None:
                _, prefix, edge = calibration
                check(point["cycle"] == edge and events[:point["events"]] == prefix,
                      "reset did not reproduce the calibrated pre-reset path and request edge")
            elif point is not None:
                check(reset_after == 1 and point["data_accepted"] == 0 and report["fetch_cancelled_requests"] == 1,
                      "reset did not cancel the first fetch")
            check(report["outcome"] == expected_outcome, f"unexpected simulator outcome {report['outcome']}")
            check(result["returncode"] == (0 if expected_outcome == "pass" else 1), "unexpected exit status")
            check(report["seed"] == seed and report["req_stall"] == req and report["rsp_stall"] == rsp,
                  "simulator changed requested stall settings/seed")
            check(report["fault"] == fault and report["fault_addr"] == fault_addr and
                  report["reset_after_request"] == reset_after, "simulator changed fault/reset options")
            compare_events(events, expected.events)
            if name in REQUIRED_FAULT_RESERVATION_CASES:
                check_fault_reservation_probe(self.cfg, events, expected.requests, self.timings[name])
            result["counter_checks"] = expected.counter_checks
            result["platform_checks"] = expected.platform_checks
            check(report["irq_start"] == irq_start and report["irq_end"] == irq_end, "bench changed the IRQ schedule")
            checks = expected.platform_checks
            check(checks["tx_bytes"] == list(uart_expected), "firmware transmission differs from the fixed UART expectation")
            check(report["uart_tx_bytes"] == report["uart_decoded_bytes"] == list(uart_expected),
                  "independent UART pin decoding/successful write sequence differs from firmware expectations")
            check(report["uart_frame_errors"] == report["uart_aborted_frames"] == report["uart_pending"] == 0,
                  "UART frame error, reset abort, or incomplete frame at firmware completion")
            # Each pin-decoded start-bit falling edge must exactly match the oracle-predicted TX completion edge;
            # combined with the C++ monitor's per-cycle level checks, data/stop-bit boundaries are clock-exact.
            check(report["uart_frame_starts"] == [f["start"] for f in checks["reset_epoch_frames"] + checks["frames"]],
                  "UART frame start edges differ from oracle predictions")
            if checks["frames"]:
                check(self.timings[name][-1]["cycle"] > checks["frames"][-1]["end"], "tohost precedes full UART frame completion")
            if irq_causes is not None:
                check([e["event_trap_cause"] for e in events if e["event_kind"] == 2] == list(irq_causes),
                      "IRQ count/priority differs from fixed firmware expectations")
            if require_busy:
                check(checks["busy_reads"] > 0, "UART busy STATUS was not actually observed")
            if require_backpressure:
                check(checks["backpressure"] > 0, "next TX request while UART was busy was not actually covered")
            if wait_address is not None:
                waits = [(index, t) for index, (e, t) in enumerate(zip(events, self.timings[name]))
                         if e["event_mem_valid"] and e["event_mem_addr"] == wait_address and
                         t.get("ex_accept_cycle", t["fetch_accept_cycle"]) < irq_start < t["mem_complete_cycle"]]
                check(bool(waits), "external IRQ did not actually fall within the specified memory instruction wait window")
                index, timing = waits[0]
                if wait_address != self.cfg.uart_tx_addr:
                    check(timing["mem_accept_cycle"] < irq_start, "RAM IRQ must occur during an accepted, pending request")
                elif m2:
                    check(timing["mem_present_cycle"] <= irq_start < timing["mem_accept_cycle"],
                          "UART IRQ must occur while a presented external TX request is backpressured")
                check(events[index + 1]["event_kind"] == 2 if not synchronous_first else
                      events[index]["event_kind"] == 1, "pending memory access/synchronous exception priority mismatch")
            if atomic_window is not None:
                atomic_irq_window(events, self.timings[name], *atomic_window, irq_start)
            if synchronous_first:
                kinds = [e["event_kind"] for e in events if e["event_kind"]]
                check(kinds[:2] == [1, 2], "synchronous access fault must precede the IRQ arriving during the wait")
            compare_counts(report, expected.counts)
            check_tohost_retirement(self.cfg, events, report)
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

    def robust_case(self, name, image, seed, req, rsp, reset_at_cycle=None, rand_init=None,
                    uart_expected=(), same_as=None, irq_start=None, irq_end=None, reset_cycles=2,
                    bus_noise=False, tag=None, fault=None, fault_addr=None, reset_effect=None):
        options = ["--seed", str(seed), "--max-cycles", "100000", "--req-stall", str(req), "--rsp-stall", str(rsp),
                   "--reset-cycles", str(reset_cycles), "--bus-noise", str(int(bus_noise))]
        if reset_at_cycle is not None:
            options += ["--reset-at-cycle", str(reset_at_cycle)]
        if rand_init is not None:
            options += ["--rand-init", str(rand_init)]
        if irq_start is not None:
            options += ["--irq-start", str(irq_start), "--irq-end", str(irq_end)]
        if fault is not None:
            options += ["--fault", fault]
        if fault_addr is not None:
            options += ["--fault-addr", hex(fault_addr)]
        result, report, events = self.invoke(name, image.elf, options)
        result["robust_tag"] = tag
        if report is None:
            return
        try:
            check(report["seed"] == seed and report["req_stall"] == req and report["rsp_stall"] == rsp and
                  report["reset_at_cycle"] == reset_at_cycle and report["rand_init"] == rand_init and
                  report["reset_cycles"] == reset_cycles and report["bus_noise"] == bus_noise and
                  report["irq_start"] == irq_start and report["irq_end"] == irq_end and
                  report["reset_after_request"] is None and report["fault"] == fault and report["fault_addr"] == fault_addr,
                  "simulator changed requested robust options")
            reset_at = None
            if reset_at_cycle is None:
                check(report["reset_point"] is None and report["resets"] == 0, "reset point appeared without a reset request")
            else:
                reset_at = reset_cut(report, self.timings[name])
                result["reset_state"] = reset_at["state"]
                if reset_effect is not None:
                    check(reset_at["state"] == reset_effect, "reset missed the intended bus/pipeline state")
            expected = reference(self.cfg, image, fault, fault_addr, reset_at=reset_at, timings=self.timings[name],
                                 irq_start=irq_start, irq_end=irq_end, initial_epoch_start=reset_cycles,
                                 pipeline_version=self.pipeline_version)
            check(expected.outcome in ("pass", "fail"), "robust fixture oracle did not terminate")
            check(report["outcome"] == expected.outcome, f"unexpected simulator outcome {report['outcome']}")
            check(result["returncode"] == (0 if expected.outcome == "pass" else 1), "unexpected exit status")
            compare_events(events, expected.events)
            compare_counts(report, expected.counts)
            check_tohost_retirement(self.cfg, events, report)
            # UART: accumulate successful writes across epochs; reset can abort only the last frame of epoch 0.
            # The decoder resets at sampling edge N and completes a frame at end, so N <= end means an abort.
            checks = expected.platform_checks
            frames = checks["reset_epoch_frames"]
            aborted = int(reset_at_cycle is not None and bool(frames) and reset_at_cycle <= frames[-1]["end"])
            decoded = [f["byte"] for f in (frames[:-1] if aborted else frames)] + checks["tx_bytes"]
            starts = [f["start"] for f in (frames[:-1] if aborted else frames) + checks["frames"]]
            check(checks["tx_bytes"] == list(uart_expected), "post-reset firmware UART output differs from expectations")
            check(report["uart_tx_bytes"] == checks["all_tx_bytes"], "UART successful write sequence differs from oracle")
            check(report["uart_decoded_bytes"] == decoded, "UART pin-decoded sequence differs from oracle")
            check(report["uart_frame_starts"] == starts, "UART frame start edges differ from oracle predictions")
            check(report["uart_aborted_frames"] == aborted and report["uart_frame_errors"] == 0 and
                  not report["uart_pending"], "UART aborted/error/pending frames differ from oracle")
            result["uart_aborted"] = aborted
            result["irq_preempted"] = checks["irq_preempted_by_reset"]
            if same_as is not None:
                check(events == self.traces.get(same_as) and
                      report["cycles"] == self.summaries.get(same_as, {}).get("cycles"),
                      "random initialization/bus noise changed the architectural trace or cycle count (missing reset or dependence on don't-care signals)")
            result["status"] = "pass"
        except (AssertionError, KeyError, ValueError, TypeError) as error:
            result["error"] = str(error)

    def firmware_case(self, name, elf_path, irq_start, irq_end, uart_expected, seed=1, req=0, rsp=0):
        """Run a cross-compiled bare-metal ELF (spec 10.4 Boot/software row).

        The Python oracle does not model compiled C; correctness is judged by
        the firmware's own checks reported through tohost, the pin-decoded UART
        transcript, and the bench-level protocol/IRQ accounting in invoke().
        """
        options = ["--seed", str(seed), "--max-cycles", "5000000", "--req-stall", str(req),
                   "--rsp-stall", str(rsp), "--irq-start", str(irq_start), "--irq-end", str(irq_end)]
        result, report, events = self.invoke(name, Path(elf_path).read_bytes(), options)
        result["platform_tag"] = "firmware_boot"
        if report is None:
            return
        try:
            check(report["outcome"] == "pass", f"firmware outcome {report['outcome']}")
            check(result["returncode"] == 0 and report["tohost_value"] == 1, "firmware exit status")
            check_tohost_retirement(self.cfg, events, report)
            text = bytes(report["uart_decoded_bytes"]).decode(errors="replace")
            check(text.rstrip("\n") == uart_expected.rstrip("\n"),
                  "firmware UART transcript differs from expectation")
            check(report["uart_tx_bytes"] == report["uart_decoded_bytes"] and
                  report["uart_frame_errors"] == 0 and report["uart_aborted_frames"] == 0,
                  "firmware UART waveform/decode mismatch")
            causes = sorted(e["event_trap_cause"] for e in events if e["event_kind"] == 2)
            check(causes == [0x80000003, 0x80000007, 0x8000000B],
                  "firmware must take exactly one MSI, MTI and MEI")
            check(sum(e["event_kind"] == 1 and e["event_trap_cause"] == 11 for e in events) == 1,
                  "firmware must take exactly one M-ECALL")
            check(any(e["event_kind"] == 0 and e["event_mem_kind"] == 3 for e in events) and
                  any(e["event_kind"] == 0 and e["event_mem_kind"] == 4 and e["event_mem_wmask"] == 15
                      for e in events),
                  "firmware must execute successful LR and SC")
            check(not any(e["event_kind"] == 1 and e["event_trap_cause"] != 11 for e in events),
                  "firmware took an unexpected synchronous fault")
            result["status"] = "pass"
        except (AssertionError, KeyError, ValueError) as error:
            result["error"] = str(error)

    def robust_coverage(self):
        valid = [item for item in self.results if item["name"].startswith("robust_") and item["status"] == "pass"]
        states = {state: sum(item.get("reset_state") == state for item in valid) for state in ROBUST_RESET_STATES}
        aborted = sum(item.get("uart_aborted", 0) for item in valid)
        rand_cases = sum("_rand_init_" in item["name"] for item in valid)
        tags = {tag: sum(item.get("robust_tag") == tag for item in valid) for tag in ROBUST_REQUIRED_TAGS}
        preempted = sum(bool(item.get("irq_preempted")) for item in valid)
        missing = [state for state, count in states.items() if not count]
        if not aborted:
            missing.append("uart_frame_abort")
        if not preempted:
            missing.append("irq_preempted_by_reset")
        if rand_cases < 4 * len(ROBUST_RAND_INIT_SEEDS):
            missing.append(f"rand_init: {rand_cases}/{4 * len(ROBUST_RAND_INIT_SEEDS)}")
        missing += [f"{tag}: {tags[tag]}/{count}" for tag, count in ROBUST_REQUIRED_TAGS.items() if tags[tag] < count]
        return {"scope": "--reset-at-cycle reset-state classification, --rand-init, --bus-noise, long resets, reset+interrupts and extended random programs; count only cases passing field-by-field oracle checks",
                "reset_state_counts": states, "uart_aborted_frames": aborted, "irq_preempted_by_reset": preempted,
                "rand_init_cases": rand_cases, "rand_init_seeds": list(ROBUST_RAND_INIT_SEEDS),
                "tag_counts": tags, "required_tag_counts": ROBUST_REQUIRED_TAGS,
                "random_seeds": list(self.random_seeds),
                "reset_cases": sum(item.get("reset_state") is not None for item in valid), "missing": missing}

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
            "scope": "Count only actual traces matching the independent oracle field by field in passing cases; independent fixed gates for six Zicsr operations and MRET",
            "required_count": 7, "required": list(REQUIRED_CSR), "observed_count": len(observed),
            "observed": observed, "missing": sorted(set(REQUIRED_CSR) - set(observed)), "retired_counts": retired,
            "required_addresses": sorted(CSR_ADDRESSES), "observed_addresses": sorted(addresses),
            "missing_addresses": sorted(CSR_ADDRESSES - addresses), "observed_absent_addresses": sorted(absent),
            "counter_checks": counter_totals,
        }

    def platform_coverage(self):
        valid = [item for item in self.results if item["status"] == "pass"]
        names = {item["name"] for item in valid}
        tags = {item.get("platform_tag") for item in valid}
        observed = set()
        causes = set()
        for item in valid:
            checks = item.get("platform_checks", {})
            observed.update(checks.get("observed", ()))
            causes.update(entry["cause"] for entry in checks.get("irq_boundaries", ()))
        required_accesses = set("""
            msip_read msip_write mtime_lo_read mtime_lo_write mtime_hi_read mtime_hi_write
            mtimecmp_lo_read mtimecmp_lo_write mtimecmp_hi_read mtimecmp_hi_write
            uart_tx_write uart_status_read
        """.split())
        required_negative = {f"platform_bad_mmio_{index}_{name}" for index, name in enumerate(
            [name.lower() for _ in range(5) for name in ("LB", "LBU", "LH", "LHU", "SB", "SH")] +
            ["lb", "lh", "lw", "lbu", "lhu", "sh", "lb", "lbu", "lh", "lhu", "sb", "sh", "sw"] +
            [name for _ in range(6) for name in ("lb", "sb", "lw", "sw")])}
        required_counts = {tag: 2 for tag in REQUIRED_PLATFORM_CASES}
        required_counts.update(irq_ram_wait=1, irq_sync_fault=1, uart_irq_wait=1, mmio_fault_isolation=4, uart_bad_busy=4)
        observed_counts = {tag: sum(item.get("platform_tag") == tag for item in valid) for tag in required_counts}
        missing = [f"{tag}: {observed_counts[tag]}/{count}" for tag, count in sorted(required_counts.items())
                   if observed_counts[tag] < count]
        missing += [f"IRQ {cause:#x}" for cause in REQUIRED_IRQ_CAUSES if cause not in causes]
        missing += sorted(required_accesses - observed)
        missing += sorted(required_negative - names)
        for address in (self.cfg.msip_addr, self.cfg.mtime_addr, self.cfg.mtimecmp_addr,
                        self.cfg.uart_tx_addr, self.cfg.uart_status_addr):
            missing += [f"platform_{kind}_denied_{address:08x}" for kind in ("fetch", "lr", "sc", "amo")
                        if f"platform_{kind}_denied_{address:08x}" not in names]
        return {"scope": "Independent fixed gates for platform cases, three IRQ causes, actual MMIO reads/writes and 67 illegal accesses; all must pass field-by-field oracle checks",
                "required_cases": sorted(REQUIRED_PLATFORM_CASES), "observed_cases": sorted(tags - {None}),
                "required_case_counts": required_counts, "observed_case_counts": observed_counts,
                "required_irq_causes": list(REQUIRED_IRQ_CAUSES), "observed_irq_causes": sorted(causes),
                "required_accesses": sorted(required_accesses), "observed_accesses": sorted(observed),
                "required_negative_count": 87, "missing": missing}

    def atomic_coverage(self):
        validated = {item["name"] for item in self.results if item["status"] == "pass"}
        retired = {name: [0, 0, 0, 0] for name in REQUIRED_ATOMIC}
        scenarios = {name: 0 for name in ("sc_success", "sc_failure", "lr_read_error", "amo_read_error",
                                         "amo_write_error", "sc_write_error")}
        for case_name in validated & self.traces.keys():
            for event, timing in zip(self.traces[case_name], self.timings[case_name]):
                name = atomic_decode(event["event_insn"]) if event["event_insn_valid"] else None
                if name not in retired:
                    continue
                if event["event_kind"] == 0:
                    retired[name][(event["event_insn"] >> 25) & 3] += 1
                    if name == "SC.W":
                        scenarios["sc_success" if event["event_mem_wmask"] == 15 else "sc_failure"] += 1
                elif event["event_kind"] == 1 and timing["mem_accept_cycle"]:
                    if name == "LR.W" and event["event_trap_cause"] == 5:
                        scenarios["lr_read_error"] += 1
                    elif name == "SC.W" and event["event_trap_cause"] == 7:
                        scenarios["sc_write_error"] += 1
                    elif name.startswith("AMO") and event["event_trap_cause"] == 7:
                        scenarios["amo_write_error" if timing["mem_write_accept_cycle"] else "amo_read_error"] += 1
        missing = [f"{name} aqrl={aqrl}" for name in REQUIRED_ATOMIC for aqrl, count in enumerate(retired[name]) if not count]
        missing += [name for name, count in scenarios.items() if not count]
        missing += sorted(REQUIRED_ATOMIC_CASES - validated)
        return {"scope": "Only oracle-validated real traces; eleven literal mnemonics, all aq/rl, fixed hazard gates; not ISA compliance",
                "required_count": 11, "required": list(REQUIRED_ATOMIC), "aqrl_counts": retired,
                "observed_count": sum(any(counts) for counts in retired.values()),
                "required_cases": sorted(REQUIRED_ATOMIC_CASES), "scenario_counts": scenarios,
                "fault_entry_reservation_cases": sorted(REQUIRED_FAULT_RESERVATION_CASES & validated), "missing": missing}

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
            expected = reference(self.cfg, image, event_limit=len(events), prefix=True, timings=self.timings["watchdog"],
                                 pipeline_version=self.pipeline_version)
            compare_events(events, expected.events)
            if self.pipeline_version == 2:
                compare_counts(report, expected.counts)  # The watchdog loop has no data requests, even after its last event.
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
        cases = invalid_cli_cases(elf, protected)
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


def invalid_cli_cases(elf, protected):
    return {
        "missing_elf": [], "unknown": ["--unknown", "1"], "negative_seed": ["--seed", "-1"],
        "overflow_seed": ["--seed", str(1 << 64)], "malformed_integer": ["--seed", "0xzz"],
        "zero_watchdog": ["--max-cycles", "0"], "overflow_stall": ["--req-stall", str(1 << 32)],
        "zero_reset": ["--reset-after-request", "0"], "invalid_fault": ["--fault", "amo"],
        "address_without_fault": ["--fault-addr", "0x80000000"],
        "duplicate": ["--seed", "1", "--seed", "2"], "missing_value": ["--seed"],
        "output_aliases_elf": ["--trace", str(elf)],
        "existing_trace": ["--trace", str(protected)],
        "existing_summary": ["--summary", str(protected)],
        "irq_start_only": ["--irq-start", "10"], "irq_end_only": ["--irq-end", "20"],
        "irq_zero": ["--irq-start", "0", "--irq-end", "20"],
        "irq_equal": ["--irq-start", "20", "--irq-end", "20"],
        "irq_reverse": ["--irq-start", "21", "--irq-end", "20"],
        "irq_negative": ["--irq-start", "-1", "--irq-end", "20"],
        "irq_overflow": ["--irq-start", "10", "--irq-end", str(1 << 64)],
        "irq_duplicate": ["--irq-start", "10", "--irq-start", "11", "--irq-end", "20"],
    }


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
        "wrong_entry": changed(24, cfg.reset_pc + 4), "compressed_with_tso_flag": changed(36, 0x11),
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
            code = MixedCode(cfg.text)
            code.li(1, left)
            code.li(2, right)
            code.emit(branch(1, 2, 6, name=name))
            code.emit16(0x0001)
            code.emit16(0x0001)
            code.finish(cfg)
            runner.case(f"rv32i_{name.lower()}_{'taken' if taken else 'untaken'}_halfword_target",
                        fixture(cfg, code, observe_regs=(1, 2)), req=5, rsp=11)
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


BASELINE_RANDOM_REGISTERS = tuple(range(9))
# Extended random register pool: all available except fixture-reserved x20 (base), x22-x24 (temporaries/branch probes), x29-x31 (expect/finish).
EXTENDED_RANDOM_REGISTERS = tuple(r for r in range(32) if r not in (20, 22, 23, 24, 29, 30, 31))


def random_fixture(cfg, seed, batch, registers=BASELINE_RANDOM_REGISTERS):
    rng = random.Random((seed << 8) | batch)
    code = Code(cfg.text)
    values = [0] * 32
    for register in registers:
        if register:
            values[register] = rng.getrandbits(32)
            code.li(register, values[register])
    base = cfg.data + 32
    code.li(20, base)
    initial = {cfg.data + 4 * index: rng.getrandbits(32) for index in range(16)}
    memory = bytearray().join(value.to_bytes(4, "little") for value in initial.values())
    operations = list(OP_REG) + list(OP_IMM) + list(LOADS) + list(STORES) + list(BRANCHES)
    rng.shuffle(operations)
    for name in operations:
        rs1, rs2, rd = (rng.choice(registers) for _ in range(3))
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
    value = {0x300: 0x1800, 0x301: 0x40000105, 0x305: cfg.mtvec_reset, 0x320: 5}.get(address, 0)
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
    masks = [(0x301, value, 0x40000105) for value in (0, MASK, 0x40000100, 0x80000000)]
    for value in (0, MASK, 0x888, 0x1800, 0x80, 8, 5, 2, *(1 << bit for bit in range(32))):
        masks += [(0x300, value, 0x1800 | (value & 0x88)), (0x304, value, value & 0x888),
                  (0x320, value, value & 5), (0x341, value, value & 0xFFFFFFFE),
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
        code = MixedCode(cfg.text)
        for address, value in ((0x300, status), (0x340, MASK), (0x342, 7), (0x343, 0x12345678)):
            code.li(1, value)
            code.emit(csr_instruction("CSRRW", 0, address, 1))
        target = code.pc + 22
        code.li(1, target | 1)
        code.emit(csr_instruction("CSRRW", 0, 0x341, 1))
        code.emit(0x30200073)
        code.emit(0)
        code.emit16(0x0001)
        for address, value in ((0x300, 0x1880 | ((status & 0x80) >> 4)), (0x341, target),
                               (0x340, MASK), (0x342, 7), (0x343, 0x12345678)):
            code.emit(csr_instruction("CSRRS", 2, address))
            code.expect(cfg, 2, value)
        code.emit(csr_instruction("CSRRS", 3, 0xB02))
        code.finish(cfg)
        runner.case(f"csr_direct_mret_{status:02x}", fixture(cfg, code), req=9, rsp=13)
    outside = (cfg.ram_base + cfg.ram_bytes) & MASK
    code = Code(cfg.text)
    code.li(1, outside | 1)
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
    # The reset jump and each instruction use two fetch requests, plus one load and two stores.
    reset_request = 2 * (1 + len(code.words)) + 3
    code.emit(lw(3, 20, 4))
    for address in (0xB00, 0xB80, 0xB02, 0xB82):
        code.emit(csr_instruction("CSRRS", 4, address))
    code.finish(cfg)
    handler = Code(cfg.ram_base + 0x600)
    handler.finish(cfg, 2)
    return fixture(cfg, code, extra_blocks=(handler,)), reset_request


def mcycle_carry_fixture(cfg, low, read_at_write):
    code = Code(cfg.text)
    code.emit(csr_instruction("CSRRWI", 0, 0xB80, 7))
    code.li(1, low)
    first = code.emit(csr_instruction("CSRRW", 0, 0xB00, 1))
    second = code.emit(csr_instruction("CSRRWI", 2, 0xB00, 0))
    code.emit(csr_instruction("CSRRS", 3, 0xB80))
    if read_at_write is not None:
        code.expect(cfg, 2, read_at_write)
    code.expect(cfg, 3, 7)
    code.finish(cfg)
    return fixture(cfg, code), first, second


def csr_counters(runner, cfg):
    # Place the second write exactly on the edge that would otherwise carry.
    name = "csr_mcycle_low_write_at_carry"
    delta = 9  # Legacy zero-stall interval; kept for the static M1 fixture audit.
    if getattr(runner, "pipeline_version", None) == 2:
        image, first, second = mcycle_carry_fixture(cfg, 0, None)
        calibration = "calibration_" + name
        runner.case(calibration, image)
        if runner.results[-1]["status"] == "pass":
            edges = {e["event_pc_before"]: t["cycle"]
                     for e, t in zip(runner.traces[calibration], runner.timings[calibration])}
            delta = edges[second] - edges[first]
        else:
            runner.results.append({"name": name, "status": "fail", "error": "mcycle write-edge calibration failed"})
            delta = None
    if delta is not None:
        check(1 < delta <= MASK, "invalid mcycle write-edge interval")
        image, _, _ = mcycle_carry_fixture(cfg, MASK - delta + 1, MASK)
        runner.case(name, image)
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
        runner.case(f"csr_counter_reset_pending_{req}_{rsp}", image, seed=71, req=req, rsp=rsp, reset_after=nth,
                    cancelled_store=cfg.data + 4)
    runner.case("csr_counter_reset_first_fetch", live, seed=59, req=11, rsp=17, reset_after=1)


def mmio_write(code, address, value, name="SW"):
    code.li(1, address)
    code.li(2, value)
    return code.emit(store(name, 2, 1))


def mmio_read(code, address, rd=3, name="LW"):
    code.li(1, address)
    return code.emit(load(name, rd, 1))


def csr_set(code, address, value):
    code.li(2, value)
    return code.emit(csr_instruction("CSRRW", 0, address, 2))


def uart_ready(code, cfg):
    code.li(1, cfg.uart_status_addr)
    loop = code.pc
    code.emit(lw(3, 1))
    code.emit(branch(3, 0, loop - code.pc))


def patch_branch(code, pc, rs1, rs2, target, name="BEQ"):
    code.words[(pc - code.address) // 4] = branch(rs1, rs2, target - pc, name=name)


def irq_handler(cfg, retrap=False):
    code = Code(cfg.mtvec_reset)
    code.emit(csr_instruction("CSRRS", 25, 0x342))
    irq = code.emit(0)
    code.emit(csr_instruction("CSRRS", 26, 0x341))
    code.emit(addi(26, 26, 4))
    code.emit(csr_instruction("CSRRW", 0, 0x341, 26))
    code.emit(0x30200073)
    patch_branch(code, irq, 25, 0, code.pc, "BLT")
    code.emit(addi(24, 24, 1))
    code.emit(csr_instruction("CSRRS", 26, 0x344))
    code.li(27, 0x8000000B)
    external = code.emit(0)
    code.li(27, 0x80000003)
    timer = code.emit(0)
    again = None
    if retrap:
        code.emit(addi(27, 0, 1))
        again = code.emit(0)
    code.li(27, cfg.msip_addr)
    code.emit(sw(0, 27))
    if again is not None:
        patch_branch(code, again, 24, 27, code.pc)
    code.emit(0x30200073)
    patch_branch(code, timer, 25, 27, code.pc, "BNE")
    code.li(27, cfg.mtimecmp_addr)
    code.emit(addi(28, 0, -1))
    code.emit(sw(28, 27))
    code.emit(sw(28, 27, 4))
    code.emit(0x30200073)
    patch_branch(code, external, 25, 27, code.pc)
    code.li(27, 0x800)
    code.emit(csr_instruction("CSRRC", 0, 0x304, 27))
    code.emit(0x30200073)
    return code


def software_irq_fixture(cfg, mode):
    code = Code(cfg.text)
    if mode == "irq_software":
        csr_set(code, 0x304, 8)
        csr_set(code, 0x300, 8)
        mmio_write(code, cfg.msip_addr, 1)
    else:
        mmio_write(code, cfg.msip_addr, 1)
        if mode == "irq_masked":
            code.emit(csr_instruction("CSRRS", 4, 0x344))
            code.expect(cfg, 4, 8)
            code.emit(addi(5, 0, 55))
        csr_set(code, 0x300 if mode == "irq_enable_mie" else 0x304, 8)
        code.emit(csr_instruction("CSRRS", 4, 0x344))
        code.expect(cfg, 4, 8)
        csr_set(code, 0x304 if mode == "irq_enable_mie" else 0x300, 8)
    code.emit(csr_instruction("CSRRS", 4, 0x344))
    code.expect(cfg, 4, 0)
    code.expect(cfg, 24, 2 if mode == "irq_mret_retrap" else 1)
    code.finish(cfg)
    return fixture(cfg, code, handler=irq_handler(cfg, mode == "irq_mret_retrap"))


def platform_pair(runner, cfg, tag, image, **options):
    for suffix, seed, req, rsp in (("zero", 0, 0, 0), ("stalled", 73, 11, 23)):
        runner.case("platform_" + tag + "_" + suffix, image, seed=seed, req=req, rsp=rsp,
                    platform_tag=tag, **options)


def platform_registers(runner, cfg):
    code = Code(cfg.text)
    for value in (0, MASK, 2, 0x80000001, 0):
        mmio_write(code, cfg.msip_addr, value)
        mmio_read(code, cfg.msip_addr)
        code.expect(cfg, 3, value & 1)
        code.emit(csr_instruction("CSRRS", 4, 0x344))
        code.expect(cfg, 4, (value & 1) << 3)
    code.finish(cfg)
    platform_pair(runner, cfg, "msip_mask", fixture(cfg, code))
    code = Code(cfg.text)
    for value in (1, 0):
        mmio_write(code, cfg.msip_addr, value)
        for name in CSR_OPS:
            code.li(2, MASK)
            code.emit(csr_instruction(name, 4, 0x344, 31 if name.endswith("I") else 2))
            code.expect(cfg, 4, value << 3)
            code.emit(csr_instruction("CSRRS", 5, 0x344))
            code.expect(cfg, 5, value << 3)
    code.finish(cfg)
    platform_pair(runner, cfg, "mip_live", fixture(cfg, code))
    for tag in ("timer_halves", "timer_rollover", "timer_inhibit", "timer_compare"):
        code = Code(cfg.text)
        if tag == "timer_inhibit":
            csr_set(code, 0x320, 5)
            code.emit(csr_instruction("CSRRS", 10, 0xB00))
        for address in (cfg.mtime_addr, cfg.mtime_addr + 4, cfg.mtimecmp_addr, cfg.mtimecmp_addr + 4):
            mmio_read(code, address)
        mmio_write(code, cfg.mtimecmp_addr, MASK)
        mmio_write(code, cfg.mtimecmp_addr + 4, 9)
        mmio_write(code, cfg.mtimecmp_addr, 0x12345678)
        for address, value in ((cfg.mtimecmp_addr, 0x12345678), (cfg.mtimecmp_addr + 4, 9)):
            mmio_read(code, address)
            code.expect(cfg, 3, value)
        mmio_write(code, cfg.mtime_addr + 4, 7)
        mmio_write(code, cfg.mtime_addr, MASK if tag == "timer_rollover" else 0x12345678)
        loop = code.pc
        mmio_read(code, cfg.mtime_addr + 4, 6)
        mmio_read(code, cfg.mtime_addr, 7)
        mmio_read(code, cfg.mtime_addr + 4, 8)
        code.emit(branch(6, 8, loop - code.pc, True))
        if tag == "timer_rollover":
            code.expect(cfg, 8, 8)
        mmio_write(code, cfg.mtime_addr + 4, 3)
        mmio_read(code, cfg.mtime_addr, 9)
        mmio_read(code, cfg.mtime_addr + 4, 8)
        code.expect(cfg, 8, 3)
        if tag == "timer_compare":
            mmio_write(code, cfg.mtimecmp_addr, 0)
            mmio_write(code, cfg.mtimecmp_addr + 4, 0)
            code.emit(csr_instruction("CSRRS", 5, 0x344))
            code.expect(cfg, 5, 0x80)
            mmio_write(code, cfg.mtimecmp_addr, MASK)
            mmio_write(code, cfg.mtimecmp_addr + 4, MASK)
            code.emit(csr_instruction("CSRRS", 5, 0x344))
            code.expect(cfg, 5, 0)
        if tag == "timer_inhibit":
            code.emit(csr_instruction("CSRRS", 11, 0xB00))
            code.emit(branch(10, 11, cfg.mtvec_reset - code.pc, True))
            mmio_read(code, cfg.mtime_addr, 12)
            code.emit(branch(9, 12, cfg.mtvec_reset - code.pc))
        code.finish(cfg)
        platform_pair(runner, cfg, tag, fixture(cfg, code))


def platform_illegal(runner, cfg):
    vectors = []
    for address in (cfg.msip_addr, cfg.mtime_addr, cfg.mtime_addr + 4,
                    cfg.mtimecmp_addr, cfg.mtimecmp_addr + 4):
        vectors.extend((name, address) for name in ("LB", "LBU", "LH", "LHU", "SB", "SH"))
    vectors.extend((name, cfg.uart_tx_addr) for name in (*LOADS, "SH"))
    vectors.extend((name, cfg.uart_status_addr) for name in ("LB", "LBU", "LH", "LHU", *STORES))
    for address in (cfg.msip_addr + 4, cfg.mtimecmp_addr + 8, cfg.mtime_addr - 4,
                    cfg.uart_tx_addr + 8, cfg.uart_tx_addr + 1, cfg.uart_status_addr + 1):
        vectors.extend((name, address) for name in ("LB", "SB", "LW", "SW"))
    for index, (name, address) in enumerate(vectors):
        code = Code(cfg.text)
        mmio_write(code, cfg.msip_addr, 1)
        mmio_write(code, cfg.mtimecmp_addr, 0x12345678)
        mmio_write(code, cfg.uart_tx_addr, 0x5A, "SB")
        uart_ready(code, cfg)
        code.li(1, address)
        code.li(2, 0xA5A5A5A5)
        is_store = name in STORES
        pc = code.emit(store(name, 2, 1) if is_store else load(name, 2, 1))
        mmio_read(code, cfg.msip_addr)
        code.expect(cfg, 3, 1)
        mmio_read(code, cfg.mtimecmp_addr)
        code.expect(cfg, 3, 0x12345678)
        mmio_read(code, cfg.mtime_addr)
        mmio_read(code, cfg.mtime_addr + 4)
        mmio_write(code, cfg.uart_tx_addr, 0xA5, "SW")
        uart_ready(code, cfg)
        code.finish(cfg)
        width = STORES[name][1] if is_store else LOADS[name][1]
        cause = (6 if is_store else 4) if address % width else (7 if is_store else 5)
        runner.case(f"platform_bad_mmio_{index}_{name.lower()}", fixture(cfg, code, handler=irq_handler(cfg)),
                    req=5, rsp=9, trap=(pc, cause, address), uart_expected=(0x5A, 0xA5),
                    platform_tag="mmio_rejection")
    for address in (cfg.msip_addr, cfg.mtime_addr, cfg.mtimecmp_addr, cfg.uart_tx_addr, cfg.uart_status_addr):
        code = Code(cfg.text)
        code.li(1, address)
        code.emit(jalr(0, 1))
        runner.case(f"platform_fetch_denied_{address:08x}", fixture(cfg, code), expected_outcome="fail",
                    trap=(address, 1, address), platform_tag="mmio_fetch_denied")
        for label, instruction in (("lr", 0x1000A1AF), ("sc", 0x1820A1AF), ("amo", 0x0020A1AF)):
            image, pc = single_fixture(cfg, instruction, lambda code, address=address: code.li(1, address))
            runner.case(f"platform_{label}_denied_{address:08x}", image, expected_outcome="fail",
                        trap=(pc, 5 if label == "lr" else 7, address), platform_tag="mmio_amo_denied")


def platform_interrupts(runner, cfg):
    for tag in ("irq_software", "irq_masked", "irq_enable_mie", "irq_enable_mstatus", "irq_mret_retrap"):
        platform_pair(runner, cfg, tag, software_irq_fixture(cfg, tag),
                      irq_causes=(0x80000003,) * (2 if tag == "irq_mret_retrap" else 1))
    code = Code(cfg.text)
    csr_set(code, 0x304, 0x80)
    csr_set(code, 0x300, 8)
    mmio_write(code, cfg.mtimecmp_addr, 0)
    mmio_write(code, cfg.mtimecmp_addr + 4, 0)
    code.emit(csr_instruction("CSRRS", 4, 0x344))
    code.expect(cfg, 4, 0)
    code.expect(cfg, 24, 1)
    code.finish(cfg)
    platform_pair(runner, cfg, "irq_timer", fixture(cfg, code, handler=irq_handler(cfg)), irq_causes=(0x80000007,))
    for tag in ("irq_external", "irq_priority"):
        platform_pair(runner, cfg, tag, irq_level_fixture(cfg, tag), irq_start=3, irq_end=90000,
                      irq_causes=REQUIRED_IRQ_CAUSES if tag == "irq_priority" else (0x8000000B,))


def uart_fixture(cfg, payload, demo=False, wait=False):
    code = Code(cfg.text)
    if demo:
        mmio_write(code, cfg.msip_addr, 1)
        csr_set(code, 0x304, 0x88)
        csr_set(code, 0x300, 8)
    if wait:
        csr_set(code, 0x304, 0x800)
        csr_set(code, 0x300, 8)
    for index, byte in enumerate(payload):
        mmio_write(code, cfg.uart_tx_addr, 0xA5A50000 | byte, "SB" if index % 2 == 0 else "SW")
        if index == 0:
            mmio_read(code, cfg.uart_status_addr)
    if demo:
        mmio_write(code, cfg.mtimecmp_addr, 0)
        mmio_write(code, cfg.mtimecmp_addr + 4, 0)
    uart_ready(code, cfg)
    code.finish(cfg)
    return fixture(cfg, code, handler=irq_handler(cfg))


def platform_waits(runner, cfg):
    for fault in (False, True):
        tag = "irq_sync_fault" if fault else "irq_ram_wait"
        code = Code(cfg.text)
        csr_set(code, 0x304, 0x800)
        csr_set(code, 0x300, 8)
        mmio_read(code, cfg.data)
        code.finish(cfg)
        image = fixture(cfg, code, handler=irq_handler(cfg))
        options = {"seed": 29, "rsp": 127, "fault": "load" if fault else None,
                   "fault_addr": cfg.data if fault else None}
        calibration = "platform_" + tag + "_calibration"
        runner.case(calibration, image, **options)
        if getattr(runner, "fixture_only", False):
            continue
        if calibration not in runner.timings or runner.results[-1]["status"] != "pass":
            runner.results.append({"name": "platform_" + tag, "status": "fail", "error": "wait-window calibration failed; no cycles fabricated"})
            continue
        pairs = zip(runner.traces[calibration], runner.timings[calibration])
        timing = next(t for e, t in pairs if e["event_mem_valid"] and e["event_mem_addr"] == cfg.data)
        start = timing["mem_accept_cycle"] + 1
        check(start < timing["mem_complete_cycle"], "RAM long-wait calibration has no usable IRQ window")
        runner.case("platform_" + tag, image, **options, irq_start=start, irq_end=90000,
                    irq_causes=(0x8000000B,), platform_tag=tag, wait_address=cfg.data, synchronous_first=fault)
    payload = b"IRQ\n"
    image = uart_fixture(cfg, payload, wait=True)
    calibration = "platform_uart_irq_calibration"
    runner.case(calibration, image, uart_expected=payload)
    if getattr(runner, "fixture_only", False):
        return
    if calibration not in runner.timings or runner.results[-1]["status"] != "pass":
        runner.results.append({"name": "platform_uart_irq_wait", "status": "fail", "error": "UART wait-window calibration failed"})
        return
    writes = [t for e, t in zip(runner.traces[calibration], runner.timings[calibration])
              if e["event_mem_addr"] == cfg.uart_tx_addr and e["event_mem_wmask"]]
    start = (writes[1]["mem_present_cycle"] if "mem_present_cycle" in writes[1]
             else writes[1]["fetch_accept_cycle"] + 1)
    check(0 < start < writes[1]["mem_accept_cycle"], "UART calibration did not cover busy backpressure")
    runner.case("platform_uart_irq_wait", image, uart_expected=payload, irq_start=start, irq_end=90000,
                irq_causes=(0x8000000B,), platform_tag="uart_irq_wait", wait_address=cfg.uart_tx_addr,
                require_backpressure=True)


def timer_carry_fixture(cfg, value, high):
    code = Code(cfg.text)
    mmio_write(code, cfg.mtime_addr + 4, 7)
    code.li(1, cfg.mtime_addr)
    code.li(2, value)
    code.emit(addi(4, 0, 9 if high else 3))
    first = code.emit(sw(2, 1))
    second = code.emit(sw(4, 1, 4 if high else 0))
    mmio_read(code, cfg.mtime_addr + 4, 6)
    mmio_read(code, cfg.mtime_addr, 7)
    code.finish(cfg)
    return fixture(cfg, code), first, second


def platform_edge_cases(runner, cfg):
    code = Code(cfg.text)
    mmio_write(code, cfg.msip_addr, 1)
    mmio_write(code, cfg.mtimecmp_addr, 0)
    mmio_write(code, cfg.mtimecmp_addr + 4, 0)
    for name in CSR_OPS:
        code.li(2, MASK)
        code.emit(csr_instruction(name, 4, 0x344, 31 if name.endswith("I") else 2))
        code.expect(cfg, 4, 0x888)
        code.emit(csr_instruction("CSRRS", 5, 0x344))
        code.expect(cfg, 5, 0x888)
    code.finish(cfg)
    platform_pair(runner, cfg, "mip_all_sources", fixture(cfg, code), irq_start=3, irq_end=90000, irq_causes=())
    code = Code(cfg.text)
    loop = code.pc
    code.emit(csr_instruction("CSRRS", 4, 0x344))
    code.emit(branch(4, 0, loop - code.pc))
    code.expect(cfg, 4, 0x800)
    loop = code.pc
    code.emit(csr_instruction("CSRRS", 4, 0x344))
    code.emit(branch(4, 0, loop - code.pc, True))
    csr_set(code, 0x304, 0x800)
    csr_set(code, 0x300, 8)
    code.finish(cfg)
    platform_pair(runner, cfg, "irq_external_level", fixture(cfg, code), irq_start=200, irq_end=2500, irq_causes=())
    code = Code(cfg.text)
    csr_set(code, 0x304, 0x80)
    csr_set(code, 0x300, 8)
    csr_set(code, 0x320, 5)
    mmio_read(code, cfg.mtime_addr, 6)
    code.emit(addi(6, 6, 1024))
    code.li(1, cfg.mtimecmp_addr)
    code.emit(addi(2, 0, -1))
    code.emit(sw(2, 1))
    code.emit(sw(0, 1, 4))
    code.emit(sw(6, 1))
    loop = code.pc
    code.emit(branch(24, 0, loop - code.pc))
    code.expect(cfg, 24, 1)
    code.finish(cfg)
    platform_pair(runner, cfg, "irq_timer_future", fixture(cfg, code, handler=irq_handler(cfg)), irq_causes=(0x80000007,))
    for kind in ("load", "store"):
        code = Code(cfg.text)
        mmio_write(code, cfg.msip_addr, 1)
        mmio_read(code, cfg.msip_addr)
        code.expect(cfg, 3, 1)
        mmio_write(code, cfg.uart_tx_addr, 0x46)
        uart_ready(code, cfg)
        code.finish(cfg)
        for address in (cfg.msip_addr, cfg.uart_tx_addr if kind == "store" else cfg.uart_status_addr):
            runner.case(f"platform_fault_isolation_{kind}_{address:08x}", fixture(cfg, code), fault=kind,
                        fault_addr=address, uart_expected=(0x46,), platform_tag="mmio_fault_isolation")
    for high in (False, True):
        image, first, second = timer_carry_fixture(cfg, 0, high)
        calibration = f"platform_timer_write_carry_{int(high)}_calibration"
        runner.case(calibration, image)
        if getattr(runner, "fixture_only", False):
            continue
        if runner.results[-1]["status"] != "pass":
            runner.results.append({"name": f"platform_timer_write_carry_{int(high)}", "status": "fail",
                                   "error": "mtime completion-edge calibration failed"})
            continue
        cycles = {e["event_pc_before"]: t["mem_complete_cycle"]
                  for e, t in zip(runner.traces[calibration], runner.timings[calibration])}
        delta = cycles[second] - cycles[first]
        check(1 < delta < MASK, "incorrect interval between consecutive mtime write completion edges")
        image, _, _ = timer_carry_fixture(cfg, (MASK - delta + 1) & MASK, high)
        name = f"platform_timer_write_carry_{int(high)}"
        runner.case(name, image, platform_tag="timer_write_carry")
        if runner.results[-1]["status"] == "pass":
            observed = {e["event_pc_before"]: t["mem_complete_cycle"]
                        for e, t in zip(runner.traces[name], runner.timings[name])}
            if observed[second] - observed[first] != delta:
                runner.results[-1].update(status="fail", error="wait interval changed after rewriting data; pre-edge carry was not actually exercised")


def platform_suite(runner, cfg):
    platform_registers(runner, cfg)
    platform_illegal(runner, cfg)
    platform_interrupts(runner, cfg)
    platform_edge_cases(runner, cfg)
    for tag, payload in (("uart_string", b"KV32 UART\r\n"), ("uart_backpressure", bytes((0, 255, 0x55, 0xAA)))):
        platform_pair(runner, cfg, tag, uart_fixture(cfg, payload), uart_expected=payload,
                      require_busy=True, require_backpressure=True)
    for name, address in (("SH", cfg.uart_tx_addr), ("LW", cfg.uart_tx_addr),
                          ("SW", cfg.uart_status_addr), ("SB", cfg.uart_tx_addr + 1)):
        code = Code(cfg.text)
        mmio_write(code, cfg.uart_tx_addr, 0x55)
        code.li(1, address)
        code.li(2, 0xFFFFFFFF)
        is_store = name in STORES
        pc = code.emit(store(name, 2, 1) if is_store else load(name, 2, 1))
        mmio_read(code, cfg.uart_status_addr)
        code.expect(cfg, 3, 0)
        uart_ready(code, cfg)
        code.finish(cfg)
        runner.case(f"platform_uart_bad_busy_{name.lower()}", fixture(cfg, code, handler=irq_handler(cfg)),
                    trap=(pc, 7 if is_store else 5, address), uart_expected=(0x55,), require_busy=True,
                    platform_tag="uart_bad_busy")
    payload = b"timer+UART+IRQ\n"
    platform_pair(runner, cfg, "platform_demo", uart_fixture(cfg, payload, demo=True), uart_expected=payload,
                  irq_causes=(0x80000003, 0x80000007))
    platform_waits(runner, cfg)


def atomic_pair(runner, name, image, **options):
    baseline = "atomic_" + name + "_zero"
    runner.case(baseline, image, **options)
    runner.case("atomic_" + name + "_stalled", image, seed=97, req=19, rsp=47,
                same_as=baseline, **options)


def emit_atomic_vector(code, cfg, vector):
    name, aqrl, old, source, rd, rs1, rs2 = vector
    code.li(20, cfg.data)
    code.li(21, old)
    code.emit(sw(21, 20))
    code.li(rs1, cfg.data)
    if name != "LR.W" and rs2 != rs1:
        code.li(rs2, source)
    source = cfg.data if rs2 == rs1 else source if rs2 else 0
    if name == "SC.W":
        code.emit(atomic_instruction("LR.W", 0, rs1, aqrl=aqrl))
    code.emit(atomic_instruction(name, rd, rs1, rs2, aqrl))
    code.expect(cfg, rd, (0 if name == "SC.W" else old) if rd else 0)
    replacement = old if name == "LR.W" else source if name == "SC.W" else amo_value(name, old, source)
    code.emit(lw(22, 20))
    code.expect(cfg, 22, replacement)
    if rd != rs1:
        code.expect(cfg, rs1, cfg.data)
    if name != "LR.W" and rd != rs2:
        code.expect(cfg, rs2, source)


def atomic_directed(runner, cfg):
    vectors = [(name, aqrl, old, source, 3, 1, 0 if name == "LR.W" else 2)
               for name in REQUIRED_ATOMIC for aqrl in range(4)
               for old in BOUNDARIES for source in (BOUNDARIES if name.startswith("AMO") else (0x89ABCDEF,))]
    aliases = [(name, aqrl, 0x87654321, MASK, rd, 1, rs2)
               for name in REQUIRED_ATOMIC for aqrl in range(4)
               for rd, rs2 in (((0, 0), (1, 0), (3, 0)) if name == "LR.W" else
                               ((0, 2), (1, 2), (2, 2), (1, 1), (3, 1), (3, 0)))]
    for label, items in (("words", vectors), ("aliases", aliases)):
        for index, image in enumerate(vector_fixtures(cfg, items, emit_atomic_vector)):
            atomic_pair(runner, f"{label}_{index}", image)
    code = Code(cfg.text)
    code.li(1, cfg.ram_base + cfg.ram_bytes - 4)
    code.li(2, MASK)
    code.emit(sw(2, 1))
    code.li(2, 1)
    code.emit(atomic_instruction("AMOADD.W", 3, 1, 2, 3))
    code.expect(cfg, 3, MASK)
    code.emit(lw(4, 1))
    code.expect(cfg, 4, 0)
    code.emit(atomic_instruction("LR.W", 0, 1))
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    code.expect(cfg, 3, 0)
    code.emit(lw(4, 1))
    code.expect(cfg, 4, 1)
    code.finish(cfg)
    atomic_pair(runner, "last_word", fixture(cfg, code))


def atomic_reservation_fixture(cfg, mode):
    code = Code(cfg.text)
    old, other, source = 0x13579BDF, 0x2468ACE0, 0x89ABCDEF
    if mode == "sc_same_value":
        source = old
    code.li(1, cfg.data)
    code.li(2, source)
    code.li(4, cfg.data + 4)
    memory = {cfg.data: old, cfg.data + 4: other}
    success = not mode.startswith("overlap_") and mode not in (
        "no_lr", "sc_fail_rd0", "wrong_address", "replacement", "same_value", "amo_same_value")
    if mode not in ("no_lr", "sc_fail_rd0"):
        rd = 0 if mode == "lr_rd0" else 3
        code.emit(atomic_instruction("LR.W", rd, 1))
        code.expect(cfg, rd, old if rd else 0)
    target = 1
    if mode in ("two_lr", "replacement", "two_lr_same"):
        target = 1 if mode == "two_lr_same" else 4
        code.emit(atomic_instruction("LR.W", 3, target, aqrl=3))
        code.expect(cfg, 3, old if target == 1 else other)
        if mode == "replacement":
            target = 1
    if mode == "wrong_address":
        code.emit(atomic_instruction("SC.W", 5, 4, 2))
        code.expect(cfg, 5, 1)
    if mode in ("same_value", "overlap_word", "nonoverlap_store") or mode.startswith(("overlap_byte", "overlap_half")):
        name, lane = ("SB", 3) if mode.startswith("overlap_byte") else ("SH", 2) if mode.startswith("overlap_half") else ("SW", 0)
        if "_lane" in mode:
            lane = int(mode[-1])
        address = cfg.data + (4 if mode == "nonoverlap_store" else 0) + lane
        value = old if mode == "same_value" else source
        code.li(6, value)
        code.emit(store(name, 6, 1, address - cfg.data))
        width = STORES[name][1]
        mask = ((1 << (8 * width)) - 1) << (8 * lane)
        base = address & ~3
        memory[base] = (memory[base] & ~mask) | ((value << (8 * lane)) & mask)
    if mode in ("overlap_amo", "nonoverlap_amo", "amo_same_value"):
        base_reg = 4 if mode == "nonoverlap_amo" else 1
        base = cfg.data if base_reg == 1 else cfg.data + 4
        code.emit(atomic_instruction("AMOADD.W", 6, base_reg, 0 if mode == "amo_same_value" else 2))
        code.expect(cfg, 6, memory[base])
        memory[base] = (memory[base] + (0 if mode == "amo_same_value" else source)) & MASK
    if mode == "fetch_load_preserve":
        code.emit(lw(6, 1))
        code.expect(cfg, 6, old)
        code.emit(lw(6, 4))
        code.expect(cfg, 6, other)
        code.emit(addi(7, 0, 9))
        loop = code.pc
        code.emit(addi(7, 7, -1))
        code.emit(branch(7, 0, loop - code.pc, True))
        code.emit(0x0000000F)
        code.emit(0x10500073)
    rd = 0 if mode in ("sc_rd0", "sc_fail_rd0") else 3
    code.emit(atomic_instruction("SC.W", rd, target, 2, 3))
    code.expect(cfg, rd, int(not success) if rd else 0)
    if success:
        memory[cfg.data if target == 1 else cfg.data + 4] = source
    if mode in ("second_sc", "sc_rd0", "sc_same_value", "replacement"):
        code.emit(atomic_instruction("SC.W", 3, 4 if mode == "replacement" else 1, 2))
        code.expect(cfg, 3, 1)
    for offset in (0, 4):
        code.emit(lw(5, 1, offset))
        code.expect(cfg, 5, memory[cfg.data + offset])
    code.finish(cfg)
    return fixture(cfg, code, initial={cfg.data: old, cfg.data + 4: other})


def atomic_trap_fixture(cfg, mode):
    code = Code(cfg.text)
    code.li(1, cfg.data)
    code.li(2, 0x89ABCDEF)
    code.emit(atomic_instruction("LR.W", 3, 1))
    if mode == "mret_loss":
        target = code.pc + 16
        code.li(6, target)
        code.emit(csr_instruction("CSRRW", 0, 0x341, 6))
        code.emit(0x30200073)
    else:
        code.emit(0 if mode == "illegal_loss" else 0x73)
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    code.expect(cfg, 3, 1)
    code.emit(lw(5, 1))
    code.expect(cfg, 5, 0x13579BDF)
    code.finish(cfg)
    handler = Code(cfg.mtvec_reset)
    handler.emit(atomic_instruction("SC.W", 5, 1, 2))
    handler.expect(cfg, 5, 1)
    handler.emit(lw(5, 1))
    handler.expect(cfg, 5, 0x13579BDF)
    if mode == "handler_lr":
        handler.emit(atomic_instruction("LR.W", 5, 1))
        handler.expect(cfg, 5, 0x13579BDF)
    handler.emit(csr_instruction("CSRRS", 6, 0x341))
    handler.emit(addi(6, 6, 4))
    handler.emit(csr_instruction("CSRRW", 0, 0x341, 6))
    handler.emit(0x30200073)
    return fixture(cfg, code, handler=handler, initial={cfg.data: 0x13579BDF})


def atomic_probe(code, cfg, read_fault=False):
    if read_fault:
        for lane in (1, 2, 3):
            code.emit(load("LBU", 17, 1, lane))
            code.expect(cfg, 17, (addi(18, 0, 37) >> (8 * lane)) & 255)
        code.emit(jalr(19, 1))
        code.expect(cfg, 18, 37)
    else:
        code.emit(lw(17, 1))
        code.expect(cfg, 17, addi(18, 0, 37))


def atomic_fault_fixture(cfg, phase, rd=3):
    name = "LR.W" if phase == "lr_read" else "SC.W" if phase == "sc_write" else "AMOADD.W"
    code = Code(cfg.text)
    code.li(1, cfg.data)
    code.li(2, 0x89ABCDEF)
    code.li(3, 0xDEADBEEF)
    if name == "SC.W":
        code.emit(atomic_instruction("LR.W", 0, 1))
    else:
        code.li(4, cfg.data + 8)
        code.emit(atomic_instruction("LR.W", 5, 4))
        code.expect(cfg, 5, 0x13579BDF)
    pc = code.emit(atomic_instruction(name, rd, 1, 0 if name == "LR.W" else 2, 3))
    code.finish(cfg)
    handler = Code(cfg.mtvec_reset)
    for register, value in ((1, cfg.data), (2, 0x89ABCDEF), (3, 0xDEADBEEF)):
        handler.emit(addi(26, register, 0))
        handler.expect(cfg, 26, value)
    handler.emit(atomic_instruction("SC.W", 6, 1 if name == "SC.W" else 4, 2))
    handler.expect(cfg, 6, 1)
    if name != "SC.W":
        handler.emit(lw(5, 4))
        handler.expect(cfg, 5, 0x13579BDF)
    atomic_probe(handler, cfg, phase.endswith("read"))
    handler.emit(csr_instruction("CSRRS", 7, 0xB02))
    handler.finish(cfg, 2)
    return fixture(cfg, code, handler=handler,
                   initial={cfg.data: addi(18, 0, 37), cfg.data + 4: jalr(0, 19), cfg.data + 8: 0x13579BDF}), pc


def check_fault_reservation_probe(cfg, events, requests, timings=None):
    reserved = cfg.data + 8
    traps = [index for index, event in enumerate(events) if event["event_kind"] != 0]
    check(len(traps) == 1, "reservation fault probe requires exactly one trap")
    trap_index = traps[0]
    trap = events[trap_index]
    operation = atomic_decode(trap["event_insn"])
    check(operation in ("LR.W", "AMOADD.W") and trap["event_mem_addr"] == cfg.data and
          trap["event_trap_cause"] == (5 if operation == "LR.W" else 7) and
          trap["event_pc_after"] == cfg.mtvec_reset, "reservation probe did not enter its access-fault handler")
    seeds = [index for index, event in enumerate(events[:trap_index]) if event["event_mem_kind"] == 3]
    probes = [index for index, event in enumerate(events) if event["event_mem_kind"] == 4]
    check(len(seeds) == len(probes) == 1, "reservation probe requires one seed LR and one handler SC")
    seed_index, probe_index = seeds[0], probes[0]
    seed, probe = events[seed_index], events[probe_index]
    check(seed_index < trap_index < probe_index and seed["event_mem_addr"] == reserved and
          seed["event_mem_rmask"] == 15 and seed["event_rd_write"] == 1 and
          seed["event_rd_data"] == seed["event_mem_rdata"] == 0x13579BDF,
          "access fault was not preceded by a successful LR on the unfaulted word")
    check(all(event["epoch"] == seed["epoch"] and event["event_insn"] != 0x30200073 and
              event["event_mem_kind"] not in (3, 4) and event["event_mem_wmask"] == 0
              for index, event in enumerate(events[seed_index + 1:probe_index], seed_index + 1)
              if index != trap_index), "reservation was replaced/consumed/cleared before the handler SC")
    check(probe["epoch"] == trap["epoch"] == seed["epoch"] and probe["event_mem_addr"] == reserved and
          cfg.mtvec_reset <= probe["event_pc_before"] < cfg.text and probe["event_rd_write"] == 1 and
          probe["event_rd_data"] == 1 and probe["event_rs2_data"] == 0x89ABCDEF and
          all(probe["event_" + key] == 0 for key in ("mem_rmask", "mem_wmask", "mem_rdata", "mem_wdata")),
          "handler SC must fail against the original reservation before any MRET")
    reads = [index for index, event in enumerate(events) if index > probe_index and
             event["event_mem_kind"] == 1 and event["event_mem_addr"] == reserved]
    check(len(reads) == 1, "handler must read back the original reserved word")
    read_index = reads[0]
    readback = events[read_index]
    check(readback["event_mem_rmask"] == 15 and readback["event_rd_write"] == 1 and
          readback["event_rd_data"] == readback["event_mem_rdata"] == 0x13579BDF and
          cfg.mtvec_reset <= readback["event_pc_before"] < cfg.text and
          all(event["event_insn"] != 0x30200073 for event in events[trap_index + 1:read_index + 1]),
          "handler readback must prove unchanged RAM before MRET")
    check([request["kind"] for request in requests if request["pc"] == probe["event_pc_before"]] == ["fetch", "fetch"],
          "handler SC issued a data request")
    reserved_requests = [request for request in requests if request["addr"] == reserved]
    check([request["pc"] for request in reserved_requests] ==
          [seed["event_pc_before"], readback["event_pc_before"]] and
          all(request["kind"] == "load" and not request["error"] and not request["cancelled"]
              for request in reserved_requests), "seed/readback must be unfaulted loads, with no reserved-word write")
    errors = [request for request in requests if request["error"]]
    check(len(errors) == 1 and errors[0]["addr"] == cfg.data and errors[0]["pc"] == trap["event_pc_before"],
          "permanent fault filter also hit the seed or handler")
    if timings is not None:
        check(all(timings[probe_index][key] == 0 for key in BUS_TIMING_KEYS - {"fetch_accept_cycle"}),
              "native timing reports a data request for the reservation-failed handler SC")


def atomic_negative(runner, cfg):
    for phase in ("lr_read", "amo_read", "amo_write", "sc_write"):
        for rd in (3, 0, 1, 2):
            image, pc = atomic_fault_fixture(cfg, phase, rd)
            atomic_pair(runner, "fault_" + phase + ("" if rd == 3 else f"_rd{rd}"), image,
                        fault="load" if phase.endswith("read") else "store", fault_addr=cfg.data,
                        expected_outcome="fail", trap=(pc, 5 if phase == "lr_read" else 7, cfg.data))
    outside = cfg.ram_base + cfg.ram_bytes
    for label, name in (("lr", "LR.W"), ("sc", "SC.W"), ("amo", "AMOADD.W")):
        for suffix, address in (("misaligned_ram", cfg.data + 1), ("misaligned_unmapped", outside + 1),
                                ("unmapped", outside), ("below_ram", cfg.ram_base - 4), ("top", 0xFFFFFFFC)):
            def setup(code, address=address):
                code.li(1, address)
                code.li(2, 0x89ABCDEF)
                code.li(3, 0xDEADBEEF)
            image, pc = single_fixture(cfg, atomic_instruction(name, 3, 1, 0 if label == "lr" else 2),
                                       setup, cfg.data, {cfg.data: 0x13579BDF}, observe_regs=(1, 2, 3))
            cause = (4 if label == "lr" else 6) if address & 3 else (5 if label == "lr" else 7)
            runner.case(f"atomic_{label}_{suffix}", image, req=7, rsp=13, expected_outcome="fail",
                        trap=(pc, cause, address))
        for index, address in enumerate((cfg.msip_addr, cfg.mtime_addr, cfg.mtime_addr + 4,
                                         cfg.mtimecmp_addr, cfg.mtimecmp_addr + 4,
                                         cfg.uart_tx_addr, cfg.uart_status_addr)):
            code = Code(cfg.text)
            mmio_write(code, cfg.msip_addr, 1)
            mmio_write(code, cfg.mtimecmp_addr, 0x12345678)
            mmio_write(code, cfg.uart_tx_addr, 0x5A)
            uart_ready(code, cfg)
            code.li(1, address)
            code.li(2, MASK)
            code.li(3, 0xDEADBEEF)
            pc = code.emit(atomic_instruction(name, 3, 1, 0 if label == "lr" else 2))
            code.expect(cfg, 3, 0xDEADBEEF)
            mmio_read(code, cfg.msip_addr)
            code.expect(cfg, 3, 1)
            mmio_read(code, cfg.mtimecmp_addr)
            code.expect(cfg, 3, 0x12345678)
            mmio_read(code, cfg.mtime_addr)
            mmio_read(code, cfg.mtime_addr + 4)
            mmio_read(code, cfg.uart_status_addr)
            code.expect(cfg, 3, 1)
            code.finish(cfg)
            runner.case("atomic_mmio_" + label + (f"_{index}" if index else ""),
                        fixture(cfg, code, handler=irq_handler(cfg)), req=5, rsp=11,
                        trap=(pc, 5 if label == "lr" else 7, address), uart_expected=(0x5A,))
    illegal = {f"width_{width}": (0x0020A1AF & ~(7 << 12)) | (width << 12)
               for width in (0, 1, 3, 4, 5, 6, 7)}
    illegal.update({f"funct5_{funct5}": (funct5 << 27) | 0x0620A1AF for funct5 in range(32)
                    if funct5 not in (0, 1, 2, 3, 4, 8, 12, 16, 20, 24, 28)})
    illegal.update({f"lr_rs2_{rs2}": 0x1600A1AF | (rs2 << 20) for rs2 in range(1, 32)})
    for label, instruction in illegal.items():
        check(mnemonic(instruction) is None, "atomic negative encoding became legal")
        def setup(code):
            code.li(1, MASK)
            code.li(2, 0x89ABCDEF)
            code.li(3, 0xDEADBEEF)
        image, pc = single_fixture(cfg, instruction, setup, cfg.data, {cfg.data: 0x13579BDF}, (1, 2, 3))
        runner.case("atomic_illegal_" + label, image, req=3, rsp=9, expected_outcome="fail", trap=(pc, 2, 0))


def atomic_counter_fixture(cfg, live=False):
    code = Code(cfg.text)
    code.li(1, cfg.data)
    code.li(2, 1)
    if live:
        code.emit(csr_instruction("CSRRS", 14, 0xB00))
    code.emit(csr_instruction("CSRRS", 10, 0xB02))
    code.emit(atomic_instruction("LR.W", 3, 1))
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    value = 1
    for name in REQUIRED_ATOMIC[2:]:
        code.emit(atomic_instruction(name, 3, 1, 2))
        value = amo_value(name, value, 1)
    code.emit(csr_instruction("CSRRS", 11, 0xB02))
    code.emit(reg_op(12, 11, 10, True))
    code.expect(cfg, 12, 13)
    code.emit(lw(5, 1))
    code.expect(cfg, 5, value)
    if live:
        code.emit(csr_instruction("CSRRS", 15, 0xB00))
        code.emit(csr_instruction("CSRRS", 16, 0xB80))
    code.finish(cfg)
    return fixture(cfg, code, initial={cfg.data: MASK})


def atomic_retry_fixture(cfg):
    code = Code(cfg.text)
    code.li(1, cfg.data)
    code.emit(addi(8, 0, 0))
    loop = code.pc
    code.emit(atomic_instruction("LR.W", 2, 1, aqrl=2))
    code.emit(addi(2, 2, 1))
    code.emit(addi(8, 8, 1))
    code.emit(atomic_instruction("SC.W", 3, 1, 2, 1))
    code.emit(branch(3, 0, loop - code.pc, True))
    check(code.pc - loop <= 64, "constrained LR/SC retry exceeds sixteen instructions")
    code.expect(cfg, 8, 1)
    code.emit(lw(5, 1))
    code.expect(cfg, 5, 0)
    code.finish(cfg)
    return fixture(cfg, code, initial={cfg.data: MASK})


def atomic_reset_fixture(cfg, amo):
    code = Code(cfg.text)
    code.emit(addi(20, 20, 0))
    code.expect(cfg, 20, 0)
    code.li(1, cfg.data)
    code.li(2, 0x89ABCDEF)
    code.emit(lw(4, 1, 8))
    second_boot = code.emit(0)
    code.emit(addi(4, 0, 1))
    code.emit(sw(4, 1, 8))
    code.li(20, 0xDEADBEEF)
    code.emit(csr_instruction("CSRRW", 0, 0x340, 20))
    code.emit(csr_instruction("CSRRWI", 0, 0x300, 8))
    code.emit(atomic_instruction("LR.W", 3, 1))
    pending_pc = code.emit(atomic_instruction("AMOADD.W", 3, 1, 2) if amo else lw(4, 1, 4))
    code.finish(cfg)
    patch_branch(code, second_boot, 4, 0, code.pc, "BNE")
    code.expect(cfg, 3, 0)
    for address, value in ((0x300, 0x1800), (0x301, 0x40000105), (0x340, 0), (0x341, 0)):
        code.emit(csr_instruction("CSRRS", 5, address))
        code.expect(cfg, 5, value)
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    code.expect(cfg, 3, 1)
    code.emit(lw(5, 1))
    code.expect(cfg, 5, 0x13579BDF)
    code.emit(atomic_instruction("LR.W", 3, 1))
    code.emit(atomic_instruction("SC.W", 3, 1, 2))
    code.expect(cfg, 3, 0)
    code.emit(lw(5, 1))
    code.expect(cfg, 5, 0x89ABCDEF)
    code.finish(cfg)
    image = fixture(cfg, code, initial={cfg.data: 0x13579BDF})
    ordinary = reference(cfg, image)
    nth = next(index + 1 for index, request in enumerate(ordinary.requests)
               if request["pc"] == pending_pc and request["kind"] == ("store" if amo else "load"))
    return image, nth


def atomic_random_fixture(cfg, seed):
    rng = random.Random(seed)
    initial = {cfg.data + offset: rng.getrandbits(32) for offset in range(0, 16, 4)}
    memory = dict(initial)
    code = Code(cfg.text)
    code.li(20, cfg.data)
    operations = list(REQUIRED_ATOMIC[2:]) * 2 + ["LRSC"] * 4
    rng.shuffle(operations)
    for name in operations:
        offset, source, rd, aqrl = rng.randrange(4) * 4, rng.getrandbits(32), rng.choice((0, 1, 2, 3)), rng.randrange(4)
        address = cfg.data + offset
        code.emit(addi(1, 20, offset))
        code.li(2, source)
        if name == "LRSC":
            code.emit(atomic_instruction("LR.W", 3, 1, aqrl=aqrl))
            code.expect(cfg, 3, memory[address])
            code.emit(atomic_instruction("SC.W", rd, 1, 2, aqrl))
            code.expect(cfg, rd, 0)
            code.emit(addi(1, 20, offset))
            code.emit(atomic_instruction("SC.W", 3, 1, 0, aqrl))
            code.expect(cfg, 3, 1)
            memory[address] = source
        else:
            code.emit(atomic_instruction(name, rd, 1, 2, aqrl))
            code.expect(cfg, rd, memory[address] if rd else 0)
            memory[address] = amo_value(name, memory[address], source)
        code.emit(lw(5, 20, offset))
        code.expect(cfg, 5, memory[address])
    for address, value in memory.items():
        code.emit(lw(5, 20, address - cfg.data))
        code.expect(cfg, 5, value)
    code.emit(csr_instruction("CSRRS", 6, 0xB02))
    code.finish(cfg)
    return fixture(cfg, code, initial=initial)


def atomic_irq_fixture(cfg, mode):
    code = Code(cfg.text)
    csr_set(code, 0x304, 0x800)
    csr_set(code, 0x300, 8)
    code.li(1, cfg.data)
    code.li(2, 0x89ABCDEF)
    code.li(3, 0xDEADBEEF)
    old = addi(18, 0, 37)
    fault = mode.startswith("sync_")
    if mode == "between":
        pc = code.emit(atomic_instruction("LR.W", 5, 1))
        code.emit(atomic_instruction("SC.W", 3, 1, 2))
        code.emit(branch(3, 24, cfg.mtvec_reset - code.pc, True))
        code.emit(lw(6, 1))
        unchanged = code.emit(0)
        code.expect(cfg, 6, 0x89ABCDEF)
        skip = code.emit(0)
        patch_branch(code, unchanged, 24, 0, code.pc, "BNE")
        code.expect(cfg, 6, old)
        code.words[(skip - code.address) // 4] = jal(0, code.pc - skip)
    else:
        pc = code.emit(atomic_instruction("AMOADD.W", 3, 1, 2))
        code.expect(cfg, 3, 0xDEADBEEF if fault else old)
        if fault:
            atomic_probe(code, cfg, mode == "sync_read")
        else:
            code.emit(lw(6, 1))
            code.expect(cfg, 6, (old + 0x89ABCDEF) & MASK)
    code.emit(csr_instruction("CSRRS", 7, 0xB02))
    code.emit(csr_instruction("CSRRS", 8, 0xB00))
    code.finish(cfg)
    handler = Code(cfg.mtvec_reset)
    if mode == "between":
        handler.emit(atomic_instruction("SC.W", 23, 1, 2))
        handler.expect(cfg, 23, 1)
        handler.emit(lw(22, 1))
        handler.expect(cfg, 22, old)
    handler.words.extend(irq_handler(cfg).words)
    return fixture(cfg, code, handler=handler,
                   initial={cfg.data: old, cfg.data + 4: jalr(0, 19)}), pc


def atomic_irq_window(events, timings, pc, window, start):
    index = next(i for i, event in enumerate(events) if event["event_pc_before"] == pc and event["event_insn_valid"])
    timing = timings[index]
    if window == "between":
        check(start == timing["cycle"] + 1, "IRQ did not arrive at the post-LR boundary")
    else:
        first, last = {"read_wait": ("mem_accept_cycle", "mem_complete_cycle"),
                       "sync_read": ("mem_accept_cycle", "mem_complete_cycle"),
                       "gap": ("mem_complete_cycle", "mem_write_accept_cycle"),
                       "write_wait": ("mem_write_accept_cycle", "mem_write_complete_cycle"),
                       "sync_write": ("mem_write_accept_cycle", "mem_write_complete_cycle")}[window]
        check(0 < timing[first] < start < timing[last], "IRQ missed the calibrated atomic phase")
    if window.startswith("sync_"):
        check(events[index]["event_kind"] == 1, "atomic synchronous fault must precede pending IRQ")
    else:
        check(events[index]["event_kind"] == 0 and events[index + 1]["event_kind"] == 2,
              "IRQ must occur only after atomic retirement")


def atomic_interrupts(runner, cfg):
    for mode in ("between", "read_wait", "gap", "write_wait", "sync_read", "sync_write"):
        image, pc = atomic_irq_fixture(cfg, mode)
        options = {"seed": 29, "req": 31, "rsp": 127}
        if mode.startswith("sync_"):
            options.update(fault="load" if mode == "sync_read" else "store", fault_addr=cfg.data,
                           trap=(pc, 7, cfg.data))
        name = "atomic_irq_" + mode
        calibration = name + "_calibration"
        runner.case(calibration, image, **options, irq_causes=())
        if getattr(runner, "fixture_only", False):
            runner.deferred.append({"name": name, "reason": "requires validated native-bus calibration; no synthetic RTL timing"})
            continue
        if calibration not in runner.timings or runner.results[-1]["status"] != "pass":
            runner.results.append({"name": name, "status": "fail", "error": "atomic IRQ calibration failed"})
            continue
        timing = next(t for e, t in zip(runner.traces[calibration], runner.timings[calibration])
                      if e["event_pc_before"] == pc and e["event_insn_valid"])
        key = ("cycle" if mode == "between" else "mem_complete_cycle" if mode == "gap" else
               "mem_write_accept_cycle" if mode in ("write_wait", "sync_write") else "mem_accept_cycle")
        start = timing[key] + 1
        try:
            if mode != "between":
                end_key = ("mem_write_accept_cycle" if mode == "gap" else "mem_write_complete_cycle"
                           if mode in ("write_wait", "sync_write") else "mem_complete_cycle")
                check(timing[key] > 0 and start < timing[end_key], "no interior atomic IRQ calibration window")
        except AssertionError as error:
            runner.results.append({"name": name, "status": "fail", "error": str(error)})
            continue
        runner.case(name, image, **options, irq_start=start, irq_end=90000, irq_causes=(0x8000000B,),
                    atomic_window=(pc, mode), synchronous_first=mode.startswith("sync_"))


def atomic_suite(runner, cfg):
    atomic_directed(runner, cfg)
    for mode in ("success", "no_lr", "wrong_address", "second_sc", "two_lr", "two_lr_same", "replacement",
                 "sc_rd0", "sc_fail_rd0", "lr_rd0", "same_value", "overlap_byte", "overlap_half", "overlap_word",
                 "overlap_amo", "nonoverlap_store", "nonoverlap_amo", "fetch_load_preserve", "sc_same_value", "amo_same_value",
                 "overlap_byte_lane0", "overlap_byte_lane1", "overlap_byte_lane2", "overlap_half_lane0"):
        atomic_pair(runner, mode, atomic_reservation_fixture(cfg, mode))
    atomic_pair(runner, "failed_sc_fault_armed", atomic_reservation_fixture(cfg, "no_lr"),
                fault="store", fault_addr=cfg.data)
    for mode in ("trap_loss", "illegal_loss", "mret_loss", "handler_lr"):
        atomic_pair(runner, mode, atomic_trap_fixture(cfg, mode))
    atomic_negative(runner, cfg)
    atomic_pair(runner, "retry", atomic_retry_fixture(cfg))
    for seed in RANDOM_SEEDS:
        runner.case(f"atomic_retry_seed_{seed}", atomic_retry_fixture(cfg), seed=seed, req=31, rsp=73,
                    same_as="atomic_retry_zero")
        image = atomic_random_fixture(cfg, seed)
        check(image.elf == atomic_random_fixture(cfg, seed).elf, "atomic random fixture is not reproducible")
        runner.case(f"atomic_random_{seed}_zero", image, seed=seed)
        runner.case(f"atomic_random_{seed}_stalled", image, seed=seed, req=23, rsp=59,
                    same_as=f"atomic_random_{seed}_zero")
    atomic_pair(runner, "counters", atomic_counter_fixture(cfg))
    for suffix, req, rsp in (("zero", 0, 0), ("stalled", 19, 47)):
        runner.case("atomic_live_counters_" + suffix, atomic_counter_fixture(cfg, True), seed=97, req=req, rsp=rsp)
    for amo in (False, True):
        image, nth = atomic_reset_fixture(cfg, amo)
        target = ("store", cfg.data) if amo else ("load", cfg.data + 4)
        atomic_pair(runner, "reset_amo_write" if amo else "reset_reservation", image, reset_after=nth,
                    reset_target=target)
    atomic_interrupts(runner, cfg)


def reset_store_fixture(cfg):
    code = Code(cfg.text)
    code.emit(addi(20, 20, 0))  # Observe zero after reset before reinitializing.
    code.emit(addi(20, 0, 99))  # Stay nonzero when a later request is cancelled to verify reset clears GPRs.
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
    return fixture(cfg, code)


ROBUST_RESET_STATES = ("boundary", "decode_execute", "ram_request_wait", "ram_outstanding",
                       "mmio_request_wait", "mmio_outstanding", "response_to_event", "amo_between_phases")
ROBUST_RAND_INIT_SEEDS = (1, 0x5EED, 0x7FFFFFFF)
# Default extended-random seeds always run; --random-seed additions add cases without changing coverage gates.
ROBUST_DEFAULT_RANDOM_SEEDS = (0x1234, 0xBEEF)
ROBUST_REQUIRED_TAGS = {"random_ext": 6, "noise": 9, "long_reset": 3, "irq_reset": 10}


def robust_reset_cycles(cfg, events, timings, uart=False, first=3):
    """Select reset edges from actual no-reset baseline timing to cover bus/pipeline states; stimuli, not expectations.
    Take only the first two occurrences of each PC in polling loops so case counts do not grow with the UART divider."""
    final = timings[-1]["cycle"]
    picks = set()
    occurrences = {}
    for e, t in zip(events[:-1], timings[:-1]):
        if e["event_kind"] == 2:
            # Interrupt entry: reset on the BOUNDARY decision edge or TRAP edge must replace the interrupt.
            picks.update((t["cycle"] - 1, t["cycle"]))
        occurrences[e["event_pc_before"]] = occurrences.get(e["event_pc_before"], 0) + 1
        if occurrences[e["event_pc_before"]] > 2:
            continue
        for key, delta in (("fetch_accept_cycle", 0), ("fetch_accept_cycle", 1), ("mem_accept_cycle", 0),
                           ("mem_accept_cycle", 1), ("mem_complete_cycle", 1), ("mem_write_accept_cycle", 0)):
            if t[key]:
                picks.add(t[key] + delta)
        picks.update((t["cycle"] - 1, t["cycle"] + 1))
        if "ex_accept_cycle" in t:
            for key in ("ex_accept_cycle", "mem_present_cycle", "mem_complete_cycle", "mem_write_complete_cycle"):
                if t[key]:
                    picks.update((t[key], t[key] + 1))
    if uart:
        # Reset mid-UART-frame: several bit periods after each successful TXDATA write completion edge.
        for e, t in zip(events, timings):
            if e["event_mem_addr"] == cfg.uart_tx_addr and e["event_mem_wmask"]:
                picks.add(t["mem_complete_cycle"] + 5 * cfg.uart_div)
    return sorted(c for c in picks if first <= c < final)


def irq_level_fixture(cfg, tag):
    code = Code(cfg.text)
    if tag == "irq_priority":
        mmio_write(code, cfg.msip_addr, 1)
        mmio_write(code, cfg.mtimecmp_addr, 0)
        mmio_write(code, cfg.mtimecmp_addr + 4, 0)
    csr_set(code, 0x304, 0x888 if tag == "irq_priority" else 0x800)
    csr_set(code, 0x300, 8)
    code.emit(csr_instruction("CSRRS", 4, 0x344))
    code.expect(cfg, 4, 0x800)
    code.expect(cfg, 24, 3 if tag == "irq_priority" else 1)
    code.finish(cfg)
    return fixture(cfg, code, handler=irq_handler(cfg))


def robust_suite(runner, cfg):
    """Arbitrary-time resets, random initialization, bus noise, long resets, reset+interrupts and extended random programs.
    The robust_ name prefix is outside the 967-case baseline inventory."""
    amo_image, _ = atomic_reset_fixture(cfg, True)
    boot = boot_fixture(cfg)
    irq_image = irq_level_fixture(cfg, "irq_priority")
    irq = {"irq_start": 3, "irq_end": 90000}
    fixtures = (("store", reset_store_fixture(cfg), 48, 11, 23, (), False, {}, None),
                ("amo", amo_image, 61, 7, 19, (), False, {}, None),
                ("uart", uart_fixture(cfg, b"KV!"), 5, 3, 0, tuple(b"KV!"), True, {}, None),
                ("irq", irq_image, 13, 5, 9, (), False, irq, "irq_reset"))
    for label, image, seed, req, rsp, payload, uart, extra, tag in fixtures:
        base = f"robust_{label}_baseline"
        runner.robust_case(base, image, seed, req, rsp, uart_expected=payload, tag=tag, **extra)
        if runner.results[-1]["status"] != "pass":
            continue
        cycles = robust_reset_cycles(cfg, runner.traces[base], runner.timings[base], uart)
        if tag == "irq_reset":
            # Keep all reset edges within ±3 cycles of interrupt entry; sample the rest uniformly to limit case counts.
            irq_edges = [t["cycle"] for e, t in zip(runner.traces[base], runner.timings[base]) if e["event_kind"] == 2]
            near = [c for c in cycles if any(abs(c - edge) <= 3 for edge in irq_edges)]
            far = [c for c in cycles if c not in near]
            cycles = sorted(near + far[::max(1, len(far) // 24)])
        for cycle in cycles:
            runner.robust_case(f"robust_{label}_reset_{cycle}", image, seed, req, rsp,
                               reset_at_cycle=cycle, uart_expected=payload, tag=tag, **extra)
        for rand_seed in ROBUST_RAND_INIT_SEEDS:
            runner.robust_case(f"robust_{label}_rand_init_{rand_seed}", image, seed, req, rsp,
                               rand_init=rand_seed, uart_expected=payload, same_as=base, tag=tag, **extra)
        runner.robust_case(f"robust_{label}_noise", image, seed, req, rsp, bus_noise=True,
                           uart_expected=payload, same_as=base, tag="noise", **extra)
    if runner.pipeline_version == 2:
        # A successful final data response retires immediately, so the legacy
        # response-to-event state must now be covered by an actual data error.
        for phase in ("amo_read", "amo_write"):
            image, pc = atomic_fault_fixture(cfg, phase)
            fault = "load" if phase == "amo_read" else "store"
            base = f"robust_{phase}_fault_baseline"
            options = {"seed": 61, "req": 7, "rsp": 19, "fault": fault, "fault_addr": cfg.data}
            runner.case(base, image, expected_outcome="fail", trap=(pc, 7, cfg.data), **options)
            name = f"robust_{phase}_reset_before_trap"
            if runner.results[-1]["status"] != "pass":
                runner.results.append({"name": name, "status": "fail", "error": "data error reset calibration failed"})
                continue
            trap_edge = next(t["cycle"] for e, t in zip(runner.traces[base], runner.timings[base])
                             if e["event_kind"] == 1 and e["event_pc_before"] == pc)
            runner.robust_case(name, image, reset_at_cycle=trap_edge, reset_effect="response_to_event", **options)
    runner.robust_case("robust_boot_baseline", boot, 42, 31, 31)
    for rand_seed in ROBUST_RAND_INIT_SEEDS:
        runner.robust_case(f"robust_boot_rand_init_{rand_seed}", boot, 42, 31, 31,
                           rand_init=rand_seed, same_as="robust_boot_baseline")
    runner.robust_case("robust_boot_noise", boot, 42, 31, 31, bus_noise=True,
                       same_as="robust_boot_baseline", tag="noise")
    # Hold reset longer than two cycles: initial reset for 7 cycles; runtime resets for 5 cycles in different bus states.
    runner.robust_case("robust_boot_long_reset", boot, 42, 31, 31, reset_cycles=7, tag="long_reset")
    base = "robust_store_long_reset_baseline"
    store = reset_store_fixture(cfg)
    runner.robust_case(base, store, 48, 11, 23, reset_cycles=5, tag="long_reset")
    if runner.results[-1]["status"] == "pass":
        cycles = robust_reset_cycles(cfg, runner.traces[base], runner.timings[base], first=6)
        for cycle in cycles[::max(1, len(cycles) // 8)]:
            runner.robust_case(f"robust_store_long_reset_{cycle}", store, 48, 11, 23, reset_cycles=5,
                               reset_at_cycle=cycle, tag="long_reset")
    # Extended random programs use all x0-x31 except fixture-reserved registers; include bus-noise reruns.
    for seed in ROBUST_DEFAULT_RANDOM_SEEDS + runner.random_seeds:
        for batch in range(2):
            image = random_fixture(cfg, seed, batch, EXTENDED_RANDOM_REGISTERS)
            base = f"robust_random_ext_{seed}_{batch}"
            runner.robust_case(base, image, seed, 11, 23, tag="random_ext")
            runner.robust_case(base + "_noise", image, seed, 11, 23, bus_noise=True, same_as=base, tag="noise")
        base = f"robust_atomic_random_{seed}"
        runner.robust_case(base, atomic_random_fixture(cfg, seed), seed, 23, 59, tag="random_ext")


def reset_model_selftest(cfg):
    """Oracle self-test: restart and pass at every reachable (events, accepted, completed) reset point with exact cancellation counts."""
    image = reset_store_fixture(cfg)
    ordinary = reference(cfg, image)
    total_events, total_requests = len(ordinary.events), len(ordinary.requests)
    reachable = cancelled = 0
    for events in range(total_events):
        for accepted in range(total_requests + 1):
            for completed in (accepted, accepted - 1):
                if completed < 0:
                    continue
                point = {"events": events, "accepted": accepted, "completed": completed, "timing": None}
                expected = reference(cfg, image, reset_at=point)
                check(expected.outcome == "pass", "fixture failed after restarting at the reset point")
                if expected.counts["resets"]:
                    reachable += 1
                    cancelled += expected.counts["cancelled_requests"]
                    check(expected.counts["cancelled_requests"] == int(accepted == completed + 1),
                          "incorrect reset-point cancellation count")
                    check(any(e["epoch"] == 1 for e in expected.events), "no new-epoch events after reset")
    check(reachable >= total_events + total_requests and cancelled == total_requests,
          f"too few reachable reset points: {reachable}, cancelled {cancelled}/{total_requests}")
    return reachable


def c_immediate(base, value, mapping):
    return base | sum(((value >> source) & 1) << dest for source, dest in mapping)


def c_ci(funct3, rd, immediate, quadrant=1):
    return c_immediate((funct3 << 13) | (rd << 7) | quadrant, immediate,
                       ((5, 12), (4, 6), (3, 5), (2, 4), (1, 3), (0, 2)))


def c_jump(offset, link=False):
    return c_immediate(0x2001 if link else 0xa001, offset,
                       ((11, 12), (10, 8), (9, 10), (8, 9), (7, 6), (6, 7),
                        (5, 2), (4, 11), (3, 5), (2, 4), (1, 3)))


def c_branch(rs1, offset, not_equal=False):
    return c_immediate((0xe001 if not_equal else 0xc001) | ((rs1 - 8) << 7), offset,
                       ((8, 12), (7, 6), (6, 5), (5, 2), (4, 11), (3, 10), (2, 4), (1, 3)))


def compressed_ram_end_fixture(cfg, insn):
    code = MixedCode(cfg.text)
    code.li(8, cfg.ram_base + cfg.ram_bytes - 2)
    code.emit16(0x8402)
    return fixture(cfg, code, ram_end_halfword=insn)


def elf_entry_fixture(cfg, width, filesz):
    code = Code(cfg.text)
    code.finish(cfg)
    image = fixture(cfg, code)
    elf = bytearray(image.elf)
    jump_offset = cfg.text - cfg.reset_pc
    entry = struct.pack("<H", c_jump(jump_offset)) if width == 2 else struct.pack("<I", jal(0, jump_offset))
    text_offset, = struct.unpack_from("<I", elf, 52 + 4)
    # Give the entry its own segment so later executable code cannot supply missing bytes.
    struct.pack_into("<I", elf, 36, int(width == 2))
    struct.pack_into("<H", elf, 44, 3)
    struct.pack_into("<IIIIIII", elf, 52 + 4, text_offset + 4, cfg.reset_pc + 4, cfg.reset_pc + 4,
                     TEXT_BYTES - 4, TEXT_BYTES - 4, 5, 4)
    struct.pack_into("<IIIIIIII", elf, 116, 1, text_offset, cfg.reset_pc, cfg.reset_pc, filesz, 4, 5, 4)
    elf[text_offset:text_offset + 4] = image.ram[:4] = entry[:filesz].ljust(4, b"\0")
    return Fixture(bytes(elf), image.ram)


def compressed_suite(runner, cfg):
    def run(name, code, **options):
        image = fixture(cfg, code, initial=options.pop("initial", None), handler=options.pop("handler", None))
        runner.case("compressed_" + name + "_zero", image, **options)
        runner.case("compressed_" + name + "_stalled", image, seed=83, req=9, rsp=17,
                    same_as="compressed_" + name + "_zero", **options)

    def arithmetic(name, insn, register, before, after, setup=None):
        code = MixedCode(cfg.text)
        code.emit16(0x0001)
        if setup is not None:
            setup(code)
        code.li(register, before)
        code.emit16(insn)
        code.expect(cfg, register, after)
        code.finish(cfg)
        run(name, code)

    for value in (-32, -1, 0, 1, 31):
        arithmetic("addi_" + str(value), c_ci(0, 9, value), 9, 0x7fffffff, (0x7fffffff + value) & MASK)
        arithmetic("li_" + str(value), c_ci(2, 31, value), 31, 77, value & MASK)
        arithmetic("andi_" + str(value), c_ci(4, 4, value) | 0x800,
                   12, 0x87654321, 0x87654321 & (value & MASK))
        if value:
            arithmetic("lui_" + str(value), c_ci(3, 3, value), 3, 77, (value << 12) & MASK)
    for shift in (0, 1, 31):
        arithmetic("slli_" + str(shift), c_ci(0, 31, shift, 2), 31, 0x80000003, (0x80000003 << shift) & MASK)
        arithmetic("srli_" + str(shift), c_ci(4, 7, shift), 15, 0x80000003, 0x80000003 >> shift)
        arithmetic("srai_" + str(shift), c_ci(4, 7, shift) | 0x400,
                   15, 0x80000003, (signed(0x80000003, 32) >> shift) & MASK)
    for index, name in enumerate(("SUB", "XOR", "OR", "AND")):
        insn = 0x8c01 | (7 << 7) | (index << 5) | (6 << 2)
        arithmetic(name.lower(), insn, 15, 0x80000000, alu_value(name, 0x80000000, 0x7fffffff),
                   lambda code: code.li(14, 0x7fffffff))
    arithmetic("mv", 0x8002 | (31 << 7) | (1 << 2), 31, 0, 0x12345678,
               lambda code: code.li(1, 0x12345678))
    arithmetic("add", 0x9002 | (31 << 7) | (31 << 2), 31, 0x80000001, 2)
    for value in (-512, -16, 16, 496):
        insn = c_immediate(0x6101, value, ((9, 12), (8, 4), (7, 3), (6, 5), (5, 2), (4, 6)))
        arithmetic("addi16sp_" + str(value), insn, 2, cfg.data, cfg.data + value)
    for value in (4, 16, 64, 1020):
        insn = c_immediate(7 << 2, value, ((9, 10), (8, 9), (7, 8), (6, 7), (5, 12), (4, 11), (3, 5), (2, 6)))
        arithmetic("addi4spn_" + str(value), insn, 15, 0, cfg.data + value, lambda code: code.li(2, cfg.data))
    code = MixedCode(cfg.text)
    for insn in (0x0001, c_ci(0, 0, -1), c_ci(2, 0, 31), c_ci(3, 0, 1),
                 c_ci(0, 0, 1, 2), 0x8006, 0x9006):
        code.emit16(insn)
        code.expect(cfg, 0, 0)
    code.finish(cfg)
    run("hints", code)
    for stack in (False, True):
        for offset in ((0, 4, 252) if stack else (0, 4, 124)):
            code = MixedCode(cfg.text)
            code.emit16(0x0001)
            code.li(2 if stack else 8, cfg.data)
            code.li(15, 0x89abcdef)
            if stack:
                load_insn = c_immediate(0x4002 | (31 << 7), offset,
                                       ((7, 3), (6, 2), (5, 12), (4, 6), (3, 5), (2, 4)))
                store_insn = c_immediate(0xc002 | (15 << 2), offset,
                                        ((7, 8), (6, 7), (5, 12), (4, 11), (3, 10), (2, 9)))
            else:
                mapping = ((6, 5), (5, 12), (4, 11), (3, 10), (2, 6))
                load_insn = c_immediate(0x4000 | (7 << 2), offset, mapping)
                store_insn = c_immediate(0xc000 | (7 << 2), offset, mapping)
            code.emit16(store_insn)
            code.emit16(load_insn)
            code.expect(cfg, 31 if stack else 15, 0x89abcdef)
            code.finish(cfg)
            run(("stack" if stack else "compact") + "_memory_" + str(offset), code)
    for link in (False, True):
        for offset in (2, 6, 30):
            code = MixedCode(cfg.text)
            code.emit16(0x0001)
            pc = code.emit16(c_jump(offset, link))
            for _ in range((offset - 2) // 2):
                code.emit16(0x9002)
            if link:
                code.expect(cfg, 1, pc + 2)
            code.finish(cfg)
            run(("jal" if link else "j") + "_forward_" + str(offset), code)
        code = MixedCode(cfg.text)
        code.emit16(c_jump(6))
        target = code.emit16(c_jump(6))
        code.emit16(0x9002)
        pc = code.emit16(c_jump(target - code.pc, link))
        if link:
            code.expect(cfg, 1, pc + 2)
        code.finish(cfg)
        run("jal_backward" if link else "j_backward", code)
    for not_equal in (False, True):
        for taken in (False, True):
            code = MixedCode(cfg.text)
            code.li(8, int(taken == not_equal))
            code.emit16(c_branch(8, 6, not_equal))
            code.emit16(c_ci(2, 9, 7))
            code.emit16(c_ci(2, 9, 9))
            code.expect(cfg, 9, 0 if taken else 9)
            code.finish(cfg)
            run(("bnez" if not_equal else "beqz") + ("_taken" if taken else "_untaken"), code)
    code = MixedCode(cfg.text)
    code.emit16(c_ci(2, 8, 3))
    loop = code.pc
    code.emit16(c_ci(0, 8, -1))
    code.emit16(c_branch(8, loop - code.pc, True))
    code.expect(cfg, 8, 0)
    code.finish(cfg)
    run("branch_backward", code)
    for link in (False, True):
        for low in (0, 1):
            code = MixedCode(cfg.text)
            code.emit16(0x0001)
            code.li(1, code.pc + 12 + low)
            pc = code.emit16((0x9002 if link else 0x8002) | (1 << 7))
            code.emit16(0x9002)  # C.EBREAK must be skipped.
            if link:
                code.expect(cfg, 1, pc + 2)
            code.finish(cfg)
            run(("jalr_overlap" if link else "jr") + "_low_" + str(low), code)
    illegal = (0x0000, 0x2000, 0x6000, 0x8000, 0xa000, 0xe000, 0x6101, 0x6181,
               0x4002, 0x8002, 0x1002, 0x9001, 0x9401, 0x9c01, 0x9c21, 0x2002, 0x6002, 0xa002, 0xe002)
    for insn in (*illegal, 0x9002):
        code = MixedCode(cfg.text)
        code.emit16(0x0001)
        pc = code.emit16(insn)
        code.finish(cfg)
        run("trap_" + f"{insn:04x}", code, expected_outcome="fail", trap=(pc, 3 if insn == 0x9002 else 2, 0))
    for instruction in (lw(5, 8), addi(5, 0, 9)):
        code = MixedCode(cfg.text)
        code.li(8, cfg.data)
        code.emit16(0x0001)
        pc = code.emit(instruction)
        code.finish(cfg)
        for half in (0, 2):
            run("fetch_fault_" + f"{instruction:08x}_{half}", code, fault="fetch", fault_addr=pc + half,
                expected_outcome="fail", trap=(pc, 1, pc + half))
    for store_op in (False, True):
        for address in (cfg.data + 2, cfg.ram_base + cfg.ram_bytes):
            code = MixedCode(cfg.text)
            code.li(8, address)
            code.emit16(0x0001)
            pc = code.emit16(0xc004 if store_op else 0x4004)
            code.finish(cfg)
            cause = (6 if store_op else 4) if address & 3 else (7 if store_op else 5)
            run("memory_trap_" + str(store_op) + "_" + f"{address:08x}", code,
                expected_outcome="fail", trap=(pc, cause, address))
    code = MixedCode(cfg.text)
    code.emit16(0x0001)
    pc = code.emit16(0x9002)
    code.expect(cfg, 5, pc)
    code.finish(cfg)
    handler = MixedCode(cfg.mtvec_reset)
    handler.emit16(0x0001)
    handler.emit(csr_instruction("CSRRS", 5, 0x341))
    handler.emit(addi(6, 5, 2))
    handler.emit(csr_instruction("CSRRW", 0, 0x341, 6))
    handler.emit(0x30200073)
    run("ebreak_mret", code, handler=handler, trap=(pc, 3, 0))
    for insn, cause in ((0x9002, 3), (0x0013, 1)):
        end = cfg.ram_base + cfg.ram_bytes
        image = compressed_ram_end_fixture(cfg, insn)
        for stalled in (False, True):
            runner.case("compressed_ram_end_" + str(cause) + "_" + str(stalled), image,
                        req=7 if stalled else 0, rsp=11 if stalled else 0, expected_outcome="fail",
                        trap=(end - 2, cause, end if cause == 1 else 0))


def pipeline_irq_suite(runner, cfg):
    # A taken jump leaves Commit idle while fetching its target. Assert MEIP
    # for one edge, on the cycle that otherwise accepts the target Store.
    code = Code(cfg.text)
    csr_set(code, 0x304, 0x800)
    csr_set(code, 0x300, 8)
    code.li(1, cfg.data)
    code.li(2, 37)
    jump = code.emit(jal(0, 16))
    for _ in range(3):
        code.emit(sw(2, 1, 4))  # Wrong-path writes must never reach the bus.
    target = code.emit(sw(2, 1))
    code.emit(lw(3, 1))
    code.expect(cfg, 3, 37)
    code.emit(lw(3, 1, 4))
    code.expect(cfg, 3, 0)
    code.finish(cfg)
    handler = Code(cfg.mtvec_reset)
    handler.emit(lw(3, 1))
    handler.expect(cfg, 3, 0)  # IRQ won EX/CM acceptance; the Store has not executed.
    handler.emit(0x30200073)
    image = fixture(cfg, code, handler=handler)
    name = "pipeline_irq_at_ex_accept"
    calibration = "calibration_" + name
    runner.case(calibration, image, irq_causes=())
    if runner.results[-1]["status"] != "pass":
        runner.results.append({"name": name, "status": "fail", "error": "idle IRQ calibration failed"})
        return
    edges = {e["event_pc_before"]: t for e, t in zip(runner.traces[calibration], runner.timings[calibration])}
    start = edges[target]["ex_accept_cycle"]
    check(edges[jump]["cycle"] + 1 < start, "calibration did not leave an idle interval before EX acceptance")
    runner.case(name, image, irq_start=start, irq_end=start + 1, irq_causes=(0x8000000B,))


def run_suite(runner, cfg):
    compressed_suite(runner, cfg)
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
        **BASELINE_ATOMIC_ILLEGAL, "compressed_word": 0x00004042,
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
    check(len(set(illegal.values())) == len(illegal), "duplicate illegal instruction fixture encoding")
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
            code = MixedCode(cfg.text)
            code.emit(addi(1, 0, int(taken == not_equal)))
            code.emit(branch(0, 1, 6, not_equal))
            code.emit16(0x0001)
            code.emit16(0x0001)
            code.finish(cfg)
            runner.case(f"{'bne' if not_equal else 'beq'}_{'taken' if taken else 'untaken'}_halfword_target",
                        fixture(cfg, code))
    code = MixedCode(cfg.text)
    pc = code.emit(jal(5, 6))
    code.emit16(0x9002)
    code.expect(cfg, 5, pc + 4)
    code.finish(cfg)
    runner.case("jal_halfword_target_link", fixture(cfg, code))
    for low in (0, 1, 2, 3):
        code = MixedCode(cfg.text)
        target = cfg.text + 16
        code.li(5, target + low)
        pc = code.emit(jalr(5, 5))
        code.emit(0)
        code.emit16(0x0001)
        code.emit16(0x0001)
        code.expect(cfg, 5, pc + 4)
        code.finish(cfg)
        runner.case(f"jalr_overlap_low_{low}", fixture(cfg, code, observe_regs=(5,)))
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
                                     ("uart_omitted", cfg.uart_tx_addr + 8, 7 if store else 5),
                                     ("timer_omitted", cfg.msip_addr + 4, 7 if store else 5),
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
    image = reset_store_fixture(cfg)
    ordinary = reference(cfg, image)
    nth = next(index + 1 for index, request in enumerate(ordinary.requests)
               if request["kind"] == "store" and request["addr"] == cfg.data + 4)
    for req, rsp in ((0, 0), (11, 23)):
        runner.case(f"reset_pending_store_req_{req}_rsp_{rsp}", image, seed=48, req=req, rsp=rsp, reset_after=nth,
                    cancelled_store=cfg.data + 4)
    code = Code(cfg.text)
    code.emit(jal(0, 0))
    runner.watchdog(fixture(cfg, code))
    for name, data in malformed_images(boot.elf, cfg).items():
        runner.reject(name, data)
    for width in (2, 4):
        name = f"elf_entry_width_{width * 8}"
        runner.case(name, elf_entry_fixture(cfg, width, width))
        for filesz in range(width // 2, width):
            runner.reject(f"entry_width_{width * 8}_with_{filesz}_file_bytes", elf_entry_fixture(cfg, width, filesz).elf)
    runner.invalid_cli(boot)
    rv32i_directed(runner, cfg)
    rv32i_faults(runner, cfg)
    rv32i_randomized(runner, cfg)
    csr_directed(runner, cfg)
    csr_traps(runner, cfg)
    csr_counters(runner, cfg)
    platform_suite(runner, cfg)
    atomic_suite(runner, cfg)
    if not getattr(runner, "fixture_only", False):
        if runner.pipeline_version == 2:
            pipeline_irq_suite(runner, cfg)
        robust_suite(runner, cfg)
        firmware_suite(runner, cfg)


FIRMWARE_ELF = ROOT / "build" / "firmware" / "bench" / "kv32-firmware.elf"
FIRMWARE_TRANSCRIPT = ("KV32 M1 firmware\nbss/stack ok\necall ok\natomic ok: 0x0000012c\n"
                       "soft irq ok\ntimer irq ok\next irq ok\nPASS\n")


def firmware_suite(runner, cfg):
    """Cross-compiled boot firmware (spec 10.4 Boot/software); needs `make firmware`."""
    path = runner.firmware_elf
    if not path.is_file():
        runner.results.append({"name": "firmware_boot", "status": "fail",
                               "error": f"{path} missing; run `make firmware` or supply --firmware-elf"})
        return
    # MEIP window opens after the firmware's local checks; exact cycles are not
    # load-bearing because the firmware waits for the interrupt with MEIE set.
    runner.firmware_case("firmware_boot", path, 100000, 4000000, FIRMWARE_TRANSCRIPT)
    runner.firmware_case("firmware_boot_stalled", path, 100000, 4000000, FIRMWARE_TRANSCRIPT,
                         seed=7, req=13, rsp=29)


def baseline_inventory(results):
    names = sorted(item["name"] for item in results
                   if not item["name"].startswith(("platform_", "cli_irq_", "required_", "atomic_", "robust_",
                                                   "firmware_", "compressed_", "elf_entry_width_", "calibration_", "pipeline_")))
    replacements = {"jal_halfword_target_link": "jal_misaligned_no_link",
                    "elf_compressed_with_tso_flag": "elf_compressed_flag"}
    legacy_names = sorted(replacements.get(name, name.replace("_halfword_target", "_pc_plus_2")) for name in names)
    digest = hashlib.sha256("\n".join(legacy_names).encode()).hexdigest()
    return {"name": "required_baseline_inventory", "status": "pass" if len(names) == BASELINE_CASES and
            digest == BASELINE_INVENTORY_SHA256 else "fail", "case_count": len(names),
            "required_count": BASELINE_CASES, "sha256": digest, "required_sha256": BASELINE_INVENTORY_SHA256}


def check_fixture_layout(cfg, image):
    check(image.elf[:7] == b"\x7fELF\x01\x01\x01" and len(image.ram) == cfg.ram_bytes, "invalid fixture format")
    phoff, = struct.unpack_from("<I", image.elf, 28)
    phentsize, phnum = struct.unpack_from("<HH", image.elf, 42)
    check(phentsize == 32 and phoff + phnum * phentsize <= len(image.elf), "invalid fixture program headers")
    spans = []
    for index in range(phnum):
        kind, offset, vaddr, address, filesz, memsz, _, _ = struct.unpack_from(
            "<IIIIIIII", image.elf, phoff + index * phentsize)
        if kind != 1:
            continue
        check(vaddr == address and cfg.contains(address, memsz), "fixture load segment outside RAM")
        check(filesz <= memsz and offset + filesz <= len(image.elf), "invalid fixture load segment size")
        if memsz:
            spans.append((address, address + memsz))
    spans.sort()
    check(all(end <= next_start for (_, end), (next_start, _) in zip(spans, spans[1:])),
          "overlapping fixture load segments")


class FixtureAudit:
    fixture_only = True

    def __init__(self, cfg):
        self.cfg = cfg
        self.results, self.deferred = [], []
        self.traces, self.timings, self.summaries = {}, {}, {}
        self.images = {}

    def case(self, name, image, seed=1, req=0, rsp=0, fault=None, fault_addr=None, reset_after=None,
             expected_outcome="pass", trap=None, same_as=None, **options):
        check(name not in self.images, "duplicate fixture name " + name)
        self.images[name] = hashlib.sha256(image.elf).hexdigest()
        check_fixture_layout(self.cfg, image)
        if same_as is not None:
            check(self.images[same_as] == self.images[name], "fixtures differ across stall settings")
        result = {"name": name, "status": "pass", "platform_tag": options.get("platform_tag")}
        self.results.append(result)
        try:
            expected = reference(self.cfg, image, fault, fault_addr, reset_after,
                                 irq_start=options.get("irq_start"), irq_end=options.get("irq_end"))
            check(expected.outcome == expected_outcome, name + ": incorrect static fixture outcome")
            if trap is not None:
                traps = [(e["event_pc_before"], e["event_trap_cause"], e["event_trap_tval"])
                         for e in expected.events if e["event_kind"] == 1]
                check(traps == [trap], name + ": incorrect static fixture exception")
            if name in REQUIRED_FAULT_RESERVATION_CASES:
                check_fault_reservation_probe(self.cfg, expected.events, expected.requests)
            self.traces[name] = expected.events
            self.summaries[name] = {"cycles": 0}
        except TimingRequired as error:
            self.deferred.append({"name": name, "reason": str(error)})

    def reject(self, name, data):
        check(type(data) is bytes and len(data) > 0, "invalid-ELF fixture is empty")
        self.results.append({"name": "elf_" + name, "status": "pass"})

    def watchdog(self, image):
        expected = reference(self.cfg, image, event_limit=10, prefix=True)
        check(expected.outcome == "timeout", "watchdog fixture exited unexpectedly")
        self.results.append({"name": "watchdog", "status": "pass"})

    def invalid_cli(self, image):
        for name in invalid_cli_cases("fixture.elf", "protected.txt"):
            self.results.append({"name": "cli_" + name, "status": "pass"})


def model_selftest(cfg):
    model = PlatformModel(cfg, irq_start=30, irq_end=40)
    check(model.pretime(3) == 0 and model.pretime(12) == 9, "incorrect mtime reset/clock formula")
    check(model.pending(29) == 0 and model.pending(30) == 0x800 and model.pending(40) == 0,
          "incorrect external level interval boundaries")
    model.msip, model.compare = 1, 0
    check(model.pending(31) == 0x888, "incorrect combination of three live sources")
    model.time = (7 << 32) | 0xFFFFFFFE
    unit_edges = {"mem_accept_cycle": 3, "mem_complete_cycle": 4, "cycle": 5, "fetch_accept_cycle": 0}
    model.transfer("store", cfg.mtime_addr, 4, 3, unit_edges)
    check(model.time == (7 << 32) | 3 and model.pretime(5) == (7 << 32) | 3,
          "low-half write failed to override this edge's carry/preserve the other pre-edge half")
    model.clock, model.time = 2, (7 << 32) | 0xFFFFFFFE
    model.transfer("store", cfg.mtime_addr + 4, 4, 9, unit_edges)
    check(model.time == (9 << 32) | MASK and model.pretime(6) == 10 << 32,
          "incorrect high-half write priority/64-bit rollover")
    model = PlatformModel(cfg)
    model.transfer("store", cfg.uart_tx_addr, 1, 0x123456A5, unit_edges)
    end = 4 + 10 * cfg.uart_div
    for edge, expected in ((end, 0), (end + 1, 1)):
        edges = {"mem_accept_cycle": edge, "mem_complete_cycle": edge + 1, "cycle": edge + 2}
        check(model.transfer("load", cfg.uart_status_addr, 4, 0, edges) == expected, "incorrect UART ready pre-edge state")
    check(model.tx_bytes == [0xA5] and model.frames[0]["stop"] == 4 + 9 * cfg.uart_div, "incorrect UART frame edges")
    for kind, address, width in (("load", cfg.uart_tx_addr, 4), ("store", cfg.uart_status_addr, 4),
                                 ("store", cfg.uart_tx_addr, 2), ("fetch", cfg.msip_addr, 4),
                                 ("store", cfg.msip_addr, 1), ("load", cfg.mtime_addr + 8, 4)):
        check(not model.permits(kind, address, width), "illegal PMA access was not rejected")
    try:
        model.transfer("load", cfg.mtime_addr, 4, 0, None)
    except TimingRequired:
        pass
    else:
        raise AssertionError("live MMIO incorrectly allowed without bench timing")


def atomic_model_selftest(cfg):
    legal = {0, 1, 2, 3, 4, 8, 12, 16, 20, 24, 28}
    for funct5 in range(32):
        for width in range(8):
            for aqrl in range(4):
                insn = (funct5 << 27) | (aqrl << 25) | (width << 12) | 0xAF
                check((atomic_decode(insn) is not None) == (width == 2 and funct5 in legal),
                      "atomic width/funct5 whitelist is not exact")
    for rs2 in range(1, 32):
        for aqrl in range(4):
            check(atomic_decode(0x100020AF | (rs2 << 20) | (aqrl << 25)) is None, "LR consumes a nonzero rs2")
    for name in REQUIRED_ATOMIC:
        for aqrl in range(4):
            check(atomic_decode(atomic_instruction(name, 3, 1, 0 if name == "LR.W" else 2, aqrl)) == name,
                  "atomic encoder/decoder mismatch")
    values = (("AMOSWAP.W", MASK, 0, 0), ("AMOADD.W", MASK, 1, 0),
              ("AMOADD.W", 0x7FFFFFFF, 1, 0x80000000), ("AMOADD.W", 0x80000000, 0x80000000, 0),
              ("AMOXOR.W", 0xAAAAAAAA, 0x55555555, MASK), ("AMOAND.W", 0xAAAAAAAA, 0x55555555, 0),
              ("AMOOR.W", 0x80000000, 1, 0x80000001),
              ("AMOMIN.W", 0x80000000, 0x7FFFFFFF, 0x80000000), ("AMOMIN.W", 0, MASK, MASK),
              ("AMOMAX.W", 0x80000000, 0x7FFFFFFF, 0x7FFFFFFF), ("AMOMAX.W", MASK, 0, 0),
              ("AMOMINU.W", 0x80000000, 0x7FFFFFFF, 0x7FFFFFFF), ("AMOMINU.W", 0, MASK, 0),
              ("AMOMAXU.W", 0x80000000, 0x7FFFFFFF, 0x80000000), ("AMOMAXU.W", 0, MASK, MASK))
    for name, old, source, expected in values:
        check(amo_value(name, old, source) == expected, "independent literal AMO arithmetic check: " + name)
    reservation = ReservationModel()
    check(not reservation.consume(0), "empty reservation matched address zero")
    reservation.reserve(0)
    check(reservation.consume(0) and not reservation.consume(0), "SC did not consume a valid address-zero reservation")
    for width in (1, 2, 4):
        for lane in range(0, 4, width):
            reservation.reserve(cfg.data)
            reservation.written(cfg.data + 4, width)
            check(reservation.word == cfg.data, "nonoverlapping write cleared reservation")
            reservation.written(cfg.data + lane, width)
            check(reservation.word is None, "overlapping write preserved reservation")
    reservation.reserve(cfg.data)
    reservation.reserve(cfg.data + 4)
    check(not reservation.consume(cfg.data) and not reservation.consume(cfg.data + 4), "mismatching SC failed to consume")
    timing = {key: 0 for key in TIMING_KEYS}
    timing.update(cycle=20, epoch_start_cycle=2, fetch_accept_cycle=4, mem_accept_cycle=7,
                  mem_complete_cycle=10, mem_write_accept_cycle=12, mem_write_complete_cycle=15)
    validate_timings([timing])
    for patch in ({"mem_accept_cycle": 0}, {"mem_write_complete_cycle": 0}, {"mem_write_accept_cycle": 9},
                  {"mem_write_accept_cycle": 15}, {"mem_write_complete_cycle": 21}):
        try:
            validate_timings([{**timing, **patch}])
        except AssertionError:
            pass
        else:
            raise AssertionError("invalid AMO phase timing accepted")
    for phase, kinds in (("lr_read", ["fetch", "fetch", "load"]), ("amo_read", ["fetch", "fetch", "load"]),
                         ("amo_write", ["fetch", "fetch", "load", "store"]), ("sc_write", ["fetch", "fetch", "store"])):
        image, pc = atomic_fault_fixture(cfg, phase)
        expected = reference(cfg, image, fault="load" if phase.endswith("read") else "store", fault_addr=cfg.data)
        check([r["kind"] for r in expected.requests if r["pc"] == pc] == kinds, "fault phase bus sequence")
        event = next(e for e in expected.events if e["event_pc_before"] == pc)
        check(event["event_kind"] == 1 and all(event["event_" + key] == 0 for key in
              ("rd_write", "rd_addr", "rd_data", "mem_rmask", "mem_wmask", "mem_rdata", "mem_wdata")),
              "faulting atomic leaked architectural effects")
        if phase != "sc_write":
            check_fault_reservation_probe(cfg, expected.events, expected.requests)
    for mode in ("no_lr", "wrong_address", "second_sc", "replacement"):
        expected = reference(cfg, atomic_reservation_fixture(cfg, mode))
        for event in expected.events:
            if event["event_mem_kind"] == 4 and event["event_mem_wmask"] == 0:
                check([r["kind"] for r in expected.requests if r["pc"] == event["event_pc_before"]] == ["fetch", "fetch"],
                      "failed SC made a physical data request")
    for amo in (False, True):
        image, nth = atomic_reset_fixture(cfg, amo)
        expected = reference(cfg, image, reset_after=nth)
        after = [e for e in expected.events if e["epoch"] == 1 and e["event_mem_kind"] in (3, 4, 5)]
        check(after[0]["event_mem_kind"] == 4 and after[0]["event_rd_data"] == 1 and
              expected.counts["cancelled_requests"] == 1, "reset did not expose SC before any fresh LR")
    check(csr_normalize(0x301, MASK) == 0x40000105 and not (0x40000105 & (1 << 12)),
          "misa must advertise exactly RV32 I+A+C, without M")


def m2_model_selftest(cfg):
    model = PlatformModel(cfg, irq_start=13, irq_end=14)
    bank = CSRBank(cfg, {})
    bank.values.update({0x300: 0x1808, 0x304: 0x888})
    check(eligible_irq(bank, model, 10, 12) is None and
          eligible_irq(bank, model, 10, 13) == (13, 0x8000000B, 0x800) and
          eligible_irq(bank, model, 14, 15) is None, "M2 idle IRQ scan lost an inclusive edge or latched a transient level")

    image, nth = atomic_reset_fixture(cfg, True)
    ordinary = reference(cfg, image)
    pc = ordinary.requests[nth - 1]["pc"]
    events = next(i for i, e in enumerate(ordinary.events) if e["event_pc_before"] == pc)
    earlier = sum(r["kind"] != "fetch" for r in ordinary.requests[:nth - 2])
    for label, accepted, completed, errors, state, fault in (
        ("gap", 1, 1, 0, "amo_between_phases", None),
        ("cancelled write", 2, 1, 0, "ram_outstanding", None),
        ("failed write", 2, 2, 1, "response_to_event", "store"),
    ):
        point = {"events": events, "accepted": earlier + accepted, "completed": earlier + completed,
                 "data_accepted": earlier + accepted, "data_completed": earlier + completed, "data_errors": errors,
                 "timing": {"cycle": 100}, "state": state}
        result = reference(cfg, image, fault=fault, fault_addr=cfg.data, reset_at=point, pipeline_version=2)
        check(result.outcome == ("fail" if fault else "pass") and result.counts["resets"] == 1 and
              result.counts["cancelled_requests"] == accepted - completed and
              result.counts["error_responses"] == errors + int(fault == "store"),
              f"M2 unretired AMO {label} did not preserve exact data counts and reset state")
    bad_point = {**point, "data_errors": 0, "state": "decode_execute"}
    try:
        reference(cfg, image, reset_at=bad_point, pipeline_version=2)
    except AssertionError as error:
        check("no corresponding retirement" in str(error), "M2 rejected the wrong reset-prefix invariant")
    else:
        raise AssertionError("M2 accepted a successful final data response without retirement")


def semantic_trace_selftest(cfg):
    image, pc = single_fixture(cfg, load("LBU", 6, 5, 2), setup=lambda c: c.li(5, cfg.data),
                               initial={cfg.data: 0x5a8034d2})
    expected = reference(cfg, image, pipeline_version=2).events
    compare_events(expected, expected)
    i = next(i for i, event in enumerate(expected) if event["event_pc_before"] == pc)
    check(expected[i]["event_mem_addr"] == cfg.data + 2 and expected[i]["event_mem_rdata"] == 0x800000
          and expected[i]["event_rd_data"] == 0x80, "independent LBU literal result")

    def reject(events, index, fields, reason):
        observed = events[:]
        observed[index] = dict(observed[index], **fields)
        try:
            compare_events(observed, events)
        except AssertionError as exc:
            check(reason in str(exc), f"wrong oracle rejection: {exc}")
        else:
            raise AssertionError(f"oracle accepted mutated {reason}")

    reject(expected, i, {"event_mem_addr": cfg.data + 6}, "event_mem_addr")
    reject(expected, i, {"event_mem_rdata": 0x810000}, "event_mem_rdata")
    reject(expected, i, {"event_mem_rdata": 0x810000, "event_rd_data": 0x81}, "event_rd_data")
    code = MixedCode(cfg.text)
    pc = code.emit16(0x4002)
    code.finish(cfg)
    expected = reference(cfg, fixture(cfg, code), pipeline_version=2).events
    i = next(i for i, event in enumerate(expected) if event["event_pc_before"] == pc)
    check(expected[i]["event_trap_cause"] == 2, "reserved C.LWSP x0 must trap")
    reject(expected, i, {"event_kind": 0, "event_pc_after": pc + 2, "event_trap_cause": 0}, "event_kind")


def fixture_selftest(cfg):
    semantic_trace_selftest(cfg)
    model_selftest(cfg)
    atomic_model_selftest(cfg)
    m2_model_selftest(cfg)
    reset_points = reset_model_selftest(cfg)
    for seed in ROBUST_DEFAULT_RANDOM_SEEDS:
        for batch in range(2):
            image = random_fixture(cfg, seed, batch, EXTENDED_RANDOM_REGISTERS)
            check(image.elf == random_fixture(cfg, seed, batch, EXTENDED_RANDOM_REGISTERS).elf,
                  "extended random fixture is not reproducible")
            check(reference(cfg, image).outcome == "pass", "extended random fixture failed the static oracle")
        check(reference(cfg, atomic_random_fixture(cfg, seed)).outcome == "pass", "atomic random fixture failed")
    min_ram_cfg = replace(cfg, ram_bytes=platform_config.HARNESS_MIN_RAM_BYTES)
    for insn in (0x9002, 0x0013):
        check_fixture_layout(min_ram_cfg, compressed_ram_end_fixture(min_ram_cfg, insn))
    audit = FixtureAudit(cfg)
    run_suite(audit, cfg)
    inventory = baseline_inventory(audit.results)
    check(inventory["status"] == "pass", "all 967 baseline cases and three original coverage gates must be preserved")
    check(REQUIRED_PLATFORM_CASES - {"irq_ram_wait", "irq_sync_fault", "uart_irq_wait", "timer_write_carry"} <=
          {item.get("platform_tag") for item in audit.results}, "fixed platform fixture inventory shrank")
    deferred_windows = {"atomic_irq_between", "atomic_irq_read_wait", "atomic_irq_gap", "atomic_irq_write_wait",
                        "atomic_irq_sync_read", "atomic_irq_sync_write"}
    check(REQUIRED_ATOMIC_CASES - deferred_windows <= {item["name"] for item in audit.results},
          "fixed atomic fixture inventory shrank")
    observed = {(atomic_decode(e["event_insn"]), (e["event_insn"] >> 25) & 3)
                for name, events in audit.traces.items() if name.startswith("atomic_")
                for e in events if e["event_kind"] == 0 and e["event_insn_valid"]}
    check(all((name, aqrl) in observed for name in REQUIRED_ATOMIC for aqrl in range(4)),
          "static atomic fixtures do not exercise every mnemonic/aqrl")
    return {"suite": "kv32-rv32ia", "fixture_version": 5, "self_test": "pass", "rtl_executed": False,
            "fixture_checks": len(audit.results), "baseline": inventory, "reset_point_selftest": reset_points,
            "expected_rtl_checks": len(audit.results) + 11 + 6,
            "calibrated_cases_not_executed": 11, "required_gates": 6,
            "atomic_fixture_checks": sum(item["name"].startswith("atomic_") for item in audit.results),
            "atomic_required": list(REQUIRED_ATOMIC), "atomic_required_cases": sorted(REQUIRED_ATOMIC_CASES),
            "fault_entry_reservation_cases": sorted(REQUIRED_FAULT_RESERVATION_CASES),
            "timing_metadata_required": sorted(TIMING_KEYS), "m2_timing_metadata_required": sorted(M2_TIMING_KEYS),
            "baseline_atomic_illegal_replacements": BASELINE_ATOMIC_ILLEGAL,
            "timing_deferred_count": len(audit.deferred), "timing_deferred": audit.deferred,
            "limitations": "In-memory encoding/layout/oracle and model unit checks only, not ISA compliance or RTL validation. "
                           "Live counters/platform cases, five platform calibrations and six atomic IRQ windows require real RTL timing."}


def main():
    parser = argparse.ArgumentParser(description="KV32 RV32IAC regression with an independent architectural oracle and M1/M2 timing checks; preserves the 967-name baseline")
    parser.add_argument("--sim", type=Path)
    parser.add_argument("--build-dir", type=Path)
    parser.add_argument("--firmware-elf", type=Path, help="override the bench firmware ELF path")
    parser.add_argument("--pipeline-version", type=int, choices=(1, 2),
                        help="required for RTL: 2 for M2, or explicit 1 for the legacy M1 archive")
    parser.add_argument("--self-test", action="store_true", help="in-memory fixture and oracle self-tests only; no RTL execution or file writes")
    parser.add_argument("--compressed-vectors", type=Path, help="write exhaustive decompressor vectors under build/")
    parser.add_argument("--timeout", type=float, default=30.0, help="external process timeout in seconds per case")
    parser.add_argument("--random-seed", type=lambda text: int(text, 0), action="append", default=[],
                        help="append an extended-random program seed (repeatable; decimal or 0x hex); case names include the seed for reproducibility")
    args = parser.parse_args()
    if args.compressed_vectors is not None:
        path = args.compressed_vectors.resolve()
        if ROOT / "build" not in path.parents:
            parser.error("--compressed-vectors must be under build/")
        path.write_text("".join(f"{decompress(insn):08x}\n" for insn in range(65536)))
        return 0
    if any(not 0 <= seed < 1 << 32 for seed in args.random_seed):
        parser.error("--random-seed must be in 0..0xFFFFFFFF")
    if args.self_test:
        try:
            cfg = Config.load()
        except platform_config.ConfigError as error:
            parser.error(f"config/platform.json: {error}")
        print(json.dumps(fixture_selftest(cfg), ensure_ascii=False, sort_keys=True))
        return 0
    if args.sim is None or args.build_dir is None:
        parser.error("RTL regression requires --sim and a --build-dir under the repository's build/ directory")
    sim = args.sim.expanduser().resolve()
    build_dir = args.build_dir.expanduser().resolve()
    if not sim.is_file() or not os.access(sim, os.X_OK):
        parser.error("--sim must name an existing executable; this runner never builds it")
    if build_dir != ROOT / "build" and ROOT / "build" not in build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    if not (0 < args.timeout < float("inf")):
        parser.error("--timeout must be finite and positive")
    if args.pipeline_version is None:
        parser.error("RTL regression requires explicit --pipeline-version 2 (M2) or 1 (legacy M1)")
    try:
        build = provenance.load_build(sim, args.pipeline_version, build_dir=build_dir)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    # Use configure.py's build-directory configuration so oracle constants match those compiled into the tested simulator.
    generated_config = build_dir / "generated" / "platform.json"
    if not generated_config.is_file():
        parser.error(f"{generated_config} does not exist; configure this BUILD_DIR with configure.py first")
    try:
        cfg = Config.load(generated_config)
    except platform_config.ConfigError as error:
        parser.error(f"{generated_config}: {error}")
    build_dir.mkdir(parents=True, exist_ok=True)
    extra_seeds = tuple(dict.fromkeys(seed for seed in args.random_seed if seed not in ROBUST_DEFAULT_RANDOM_SEEDS))
    firmware_elf = args.firmware_elf.expanduser().resolve() if args.firmware_elf is not None else None
    runner = Runner(build, build_dir, cfg, args.timeout, extra_seeds, firmware_elf)
    generator = provenance.tool_identity(__file__, provenance.__file__, platform_config.__file__)
    firmware_input = {"path": str(runner.firmware_elf), "sha256": provenance.sha256(runner.firmware_elf)} if runner.firmware_elf.is_file() else None
    fatal = None
    try:
        run_suite(runner, cfg)
    except Exception as error:
        fatal = f"{type(error).__name__}: {error}"
        runner.results.append({"name": "fixture_runner", "status": "fail", "error": fatal})
    provenance.verify_tool_identity(generator)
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
    platform_coverage = runner.platform_coverage()
    runner.results.append({"name": "required_platform_coverage", "status": "fail" if platform_coverage["missing"] else "pass",
                           "missing": platform_coverage["missing"]})
    atomic_coverage = runner.atomic_coverage()
    runner.results.append({"name": "required_atomic_coverage", "status": "fail" if atomic_coverage["missing"] else "pass",
                           "missing": atomic_coverage["missing"]})
    robust_coverage = runner.robust_coverage()
    runner.results.append({"name": "required_robust_coverage", "status": "fail" if robust_coverage["missing"] else "pass",
                           "missing": robust_coverage["missing"]})
    runner.results.append(baseline_inventory(runner.results))
    failed = sum(item["status"] != "pass" for item in runner.results)
    status = int(failed != 0 or fatal is not None)
    m2 = runner.pipeline_version == 2
    results = {
        "schema_version": 1, "suite": "kv32-rv32ia", "fixture_version": 5, "pipeline_version": runner.pipeline_version,
        "generator": "Standard-library RV32IA/Zicsr encoder and independent instruction/reservation/counter/IRQ/MMIO oracle",
        "misa": 0x40000105, "baseline_atomic_illegal_replacements": BASELINE_ATOMIC_ILLEGAL,
        "atomic_coverage": atomic_coverage, "robust_coverage": robust_coverage,
        "atomic_contract": {
            "first_pair": "mem_accept_cycle/mem_complete_cycle identify the FIRST data request: LR read, SC write, ordinary access, AMO read",
            "second_pair": "mem_write_accept_cycle/mem_write_complete_cycle identify ONLY the second AMO write; all absent/preflight/failed-SC pairs are zero",
            "errors": "LR/AMO read error has first pair only; AMO write error has both pairs; all architectural masks/data and rd effects are zero on faults",
            "trace": "Existing event fields only; mem_kind 3=LR, 4=SC, 5=AMO; LR rs2 fields unused/zero",
            "reservation": "None or aligned word; independently derived from successful LR, consuming SC, overlapping writes, traps, MRET and reset",
            "bus": ("Exact physical data totals after subtracting independently monitored fetch counts; reset prefixes replay only legal data phases"
                    if m2 else "Exact native request/response/error/cancellation/store totals"),
            "irq": "Independent idle-edge prediction; baseline MON cycles calibrate LR/SC boundary and AMO read/gap/write windows",
            "read_fault_probe": "Persistent load-address faults are checked with upper-byte loads plus execution/fetch of a known RAM instruction and return word",
        },
        "provenance_schema": 1, "build": build.evidence(), "firmware_input": firmware_input,
        "fixture_generator": generator, "execution_argv": [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
        "config": cfg.__dict__, "sim": str(sim), "sim_sha256": build.sha256,
        "python": sys.version, "host": platform.platform(), "run_directory": str(runner.run_dir),
        "coverage": coverage, "csr_coverage": csr_coverage, "platform_coverage": platform_coverage,
        "platform_timing_checks": {
            "mtime": "reset post-edge=0; last-write post-edge anchor plus edge difference minus 1 gives pre-edge state; software writes override whole-counter increment only at the MON completion edge",
            "reads": "Predict MMIO data only from independent pre-edge state at request acceptance; sample mip at CSR COMMIT pre-edge; never input DUT read values/cause",
            "interrupts": ("MEI>MSI>MTI on every idle edge through EX/CM acceptance or the IRQ selection edge; Trap on the next edge"
                           if m2 else "MEI>MSI>MTI at the first post-event/reset edge; Trap on the next edge"),
            "uart": "Start at successful TX completion C; clear busy at C+10DIV; M2 backpressure requires MON presentation during busy",
            "waveform": "Require independent bench pin decoding decoded==tx==fixed expectation, with zero frame errors/aborts/pending frames; this runner does not read VCD",
        },
        "counter_timing_checks": {
            "metadata_required": sorted(M2_TIMING_KEYS if m2 else TIMING_KEYS), "initial_epoch_start_cycle": 2,
            "model": "64-bit counters reset to 0; previous event post-edge value plus cycle difference minus 1 gives COMMIT/TRAP pre-edge value; no RTL CSR return values are inputs",
            "edge_rules": "Old CY/IR determine this edge's automatic increment; explicit writes to either half override the whole counter's increment at this edge and preserve the other half's pre-edge value; exceptions do not retire",
            "read_rules": "CSR read/RMW reads COMMIT pre-edge state; compare all architectural fields exactly; live mcycle reads without timing fail immediately",
            "epoch_rules": "start is fixed within an epoch, increases across epochs and follows the previous event; epoch must match reference reset; order resets to 0",
            "stall_rules": "Store timing metadata separately; compare architectural traces across stalls with frozen counters; independently validate free-running counters exactly using each bench's timing",
            "validated_counts": csr_coverage["counter_checks"],
        },
        "random_seeds": list(RANDOM_SEEDS), "random_batches_per_seed": 2,
        "extended_random_seeds": list(ROBUST_DEFAULT_RANDOM_SEEDS + extra_seeds),
        "fixture_limits": {"text_bytes": TEXT_BYTES, "code_words": (TEXT_BYTES - 0x200) // 4,
                           "reference_event_limit": 2000, "sim_max_cycles_per_case": 100000,
                           "random_scratch_bytes": 64},
        "limitations": ["Expects misa=0x40000105 (RV32 I+A+C), six Zicsr operations, MRET and WFI-as-NOP; M/Zacas/Zabha remain excluded",
                        "Independent Python oracle, not Sail/ACT4 integration or ISA compliance; no concurrent masters or external reservation invalidation",
                        "Independent C++ monitor reports full UART frame pin samples and bit-period errors; Python checks decoded/tx/fixed expectations and ready/backpressure timing",
                        "Preserve RAM/CSR reset-cancellation regressions; robust_ cases reset at arbitrary rising edges from actual baseline timing (request waits, outstanding RAM/MMIO, response-to-commit gaps, between AMO phases, mid-UART-frame) and rerun with random initialization",
                        "Coverage is based on actual validated traces; no claim of exhaustive operand/path coverage or architectural compliance",
                        "Bench must provide cycle/epoch/epoch_start_cycle; the model neither observes internal RTL counters nor ignores dynamic CSR fields",
                        "External main handles runtime builds and RTL regression; this runner never builds, and tool versions and assertion-enabled builds must be provided externally",
                        "Fetch-fault events strictly require all-zero mem_* descriptors (no decoded memory operation)"],
        "cases": runner.results, "passed": len(runner.results) - failed, "failed": failed, "exit_status": status,
    }
    text = json.dumps(results, indent=2, sort_keys=True) + "\n"
    # Write reports only in a new exclusive run directory; do not follow or overwrite existing fixed files in BUILD_DIR.
    report_path = runner.run_dir / "results.json"
    with report_path.open("x") as report:
        report.write(text)
    provenance.seal_regression_results(report_path)
    print(json.dumps({"results": str(report_path), "run_directory": str(runner.run_dir),
                      "cases": [{"name": item["name"], "status": item["status"], "error": item.get("error")}
                                for item in runner.results],
                        "coverage": coverage, "csr_coverage": csr_coverage, "platform_coverage": platform_coverage,
                        "atomic_coverage": atomic_coverage, "atomic_contract": results["atomic_contract"],
                        "counter_timing_checks": results["counter_timing_checks"],
                       "suite": results["suite"], "fixture_version": results["fixture_version"],
                       "passed": results["passed"], "failed": failed, "exit_status": status}, sort_keys=True))
    return status


if __name__ == "__main__":
    sys.exit(main())
