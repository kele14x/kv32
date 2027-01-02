"""Strict architectural event comparison against the Sail 0.16 text trace."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from kv32_provenance import load_regression_results, read_json, sha256, tool_identity, unique_object
from run_tests import CSR_ADDRESSES, CSRBank, alu_value, amo_value, csr_normalize, decompress, mnemonic

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SAIL_CONFIG = ROOT / "arch-test" / "kv32-rv32ia" / "sail.json"
DEVIATIONS_PATH = Path(__file__).resolve().with_name("sail_diff_deviations.json")
WORD = 0xFFFFFFFF
COUNTERS = {0xB00, 0xB80, 0xB02, 0xB82}
EXCLUSIONS = {
    "stimulus": "Runtime reset, injected bus faults and an external IRQ window have no Sail replay.",
    "counter": "Sail and KV32 use different clocks and bootstrap retirement counts. KV32 explicit counter effects are checked against CSRBank using bench timing.",
    "mip": "The models have different live interrupt wires and CLINT timing. Compare access intent and writeback wiring, not equality of the input levels.",
    "mtime": "Sail CLINT and KV32 use different clocks. Only the two matched mtime words are value sources.",
    "uart-status": "Sail has no UART timing model. At the matched status word, Sail reads zero and KV32 exposes the live ready bit. Address, width, reserved bits and load writeback are checked.",
    "mtimecmp-reset": "Sail resets mtimecmp to zero, KV32 to all-ones. This is checked explicitly and ends on an aligned store to that half.",
    "mstatus-mpp": "Sail resets MPP=0 and models lower privilege; KV32 fixes MPP=3. Compare other fields and check the DUT MPP independently. Non-M execution is not equivalent.",
    "sail-csr-read-not-logged": "Sail logs no explicit read on CSR RMW, and can omit reads with rd=x0. Use the observed GPR destination, tracked CSR state, or the independent timed KV32 counter contract as indicated.",
    "long-prefix": "For a matched illegal unsupported-length instruction KV32 retains only the zero-extended low halfword; compare its exact bits, PC, cause and tval.",
    "termination": "Compare through the first nonzero full-word store to the configured tohost address. The strictly parsed Sail tail after that store is outside the guest comparison.",
}

HEX = r"0x([0-9A-Fa-f]+)"
INSTR_RE = re.compile(rf"\[(\d+)\] \[(M|S|U|VS|VU)\]: {HEX} \({HEX}\) \S.*")
GPR_RE = re.compile(rf"x(\d+) <- {HEX}")
CSR_RE = re.compile(rf"CSR \S+ \({HEX}\) (->|<-) {HEX}")
MEM_RE = re.compile(rf"mem\[(RW|R|W|X),{HEX}\] (->|<-) {HEX}")
TRAP_RE = re.compile(rf"handling (exc|int)#(\S+) at priv (M|S|U|VS|VU) \| tval={HEX} \| tval2={HEX} \| tinst={HEX}")
TRAPPING_RE = re.compile(r"trapping from (M|S|U|VS|VU) to (M|S|U|VS|VU) to handle (\S+)")
RETURN_RE = re.compile(r"ret-ing from (M|S|U|VS|VU) to (M|S|U|VS|VU)")
CAUSES = {
    "misaligned-fetch": 0, "fetch-access-fault": 1, "illegal-instruction": 2,
    "breakpoint": 3, "software-breakpoint": 3, "misaligned-load": 4,
    "load-access-fault": 5, "misaligned-store": 6, "misaligned-store/amo": 6,
    "store-access-fault": 7, "store/amo-access-fault": 7, "u-call": 8,
    "s-call": 9, "m-call": 11, "fetch-page-fault": 12, "load-page-fault": 13,
    "store-page-fault": 15,
}
INT_CAUSES = {"machine-software-interrupt": 0x80000003,
              "machine-timer-interrupt": 0x80000007, "machine-external-interrupt": 0x8000000B}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_sail(path):
    """Parse observed step blocks; a fetch fault takes a step without an instruction line."""
    text = Path(path).read_text()
    require(text.endswith("\n\n"), "Sail trace lacks final step delimiter (empty or truncated)")
    events = []
    for block in text.split("\n\n")[:-1]:
        ev = {"gpr": {}, "csr_rd": {}, "csr_wr": {}, "mem": [], "trap": None,
              "insn": None, "transition": None, "pending": None}
        fetch = []
        trapping = None
        for line in block.splitlines():
            err = f"Sail step {len(events)}: malformed/duplicate record {line!r}"
            if m := INSTR_RE.fullmatch(line):
                require(ev["insn"] is None and int(m[1]) == len(events), err)
                ev.update(index=int(m[1]), priv=m[2], pc=int(m[3], 16), insn=int(m[4], 16))
                require(ev["pc"] <= WORD and ev["insn"] <= WORD, err)
            elif m := GPR_RE.fullmatch(line):
                reg, value = int(m[1]), int(m[2], 16)
                require(ev["insn"] is not None and 0 < reg < 32 and reg not in ev["gpr"] and value <= WORD, err)
                ev["gpr"][reg] = value
            elif m := CSR_RE.fullmatch(line):
                address, value = int(m[1], 16), int(m[3], 16)
                require(address < 4096 and value <= WORD, err)
                # The asynchronous mip notification precedes fetch. An explicit
                # mip write, if any, belongs to the decoded instruction below.
                if address == 0x344 and m[2] == "<-" and not fetch and ev["insn"] is None and not ev["trap"]:
                    require(ev["pending"] is None and not value & ~0x888, err)
                    ev["pending"] = value
                else:
                    records = ev["csr_rd" if m[2] == "->" else "csr_wr"]
                    require((ev["insn"] is not None or ev["trap"]) and address not in records, err)
                    records[address] = value
            elif m := MEM_RE.fullmatch(line):
                kind, address, write, digits = m[1], int(m[2], 16), m[3] == "<-", m[4]
                # In Sail 0.16 the printed bitvector width is preserved, even for zero.
                require(address <= WORD and len(digits) in (2, 4, 8), err)
                if kind == "X":
                    require(not write and len(digits) == 4 and ev["insn"] is None, err)
                    fetch.append((address, int(digits, 16)))
                else:
                    require(ev["insn"] is not None and kind in (("W", "RW") if write else ("R", "RW")), err)
                    ev["mem"].append((kind + ("-write" if write else ""), address, len(digits) // 2, int(digits, 16)))
            elif m := TRAPPING_RE.fullmatch(line):
                require(trapping is None, err)
                trapping = m.groups()
            elif m := TRAP_RE.fullmatch(line):
                table = CAUSES if m[1] == "exc" else INT_CAUSES
                require(ev["trap"] is None and m[2] in table and all(int(m[i], 16) <= WORD for i in (4, 5, 6)), err)
                if m[1] == "exc":
                    require(trapping is not None and (trapping[1], trapping[2]) == (m[3], m[2]), err)
                else:
                    require(trapping is None and ev["insn"] is None and not fetch and m[3] == "M", err)
                origin = trapping[0] if trapping is not None else m[3]
                ev["trap"] = {"cause": table[m[2]], "tval": int(m[4], 16), "name": m[2],
                              "priv": origin, "target_priv": m[3]}
            elif m := RETURN_RE.fullmatch(line):
                require(ev["insn"] == 0x30200073 and ev["transition"] is None and ev["priv"] == m[1], err)
                ev["transition"] = m.groups()
            else:
                raise ValueError(err)
        require(trapping is None or ev["trap"] is not None, f"Sail step {len(events)}: incomplete trap")
        if ev["insn"] is None:
            require(ev["trap"] is not None and 0x341 in ev["csr_wr"] and 0x300 in ev["csr_wr"],
                    f"Sail step {len(events)}: missing instruction or complete fetch trap")
            ev.update(index=len(events), pc=ev["csr_wr"][0x341], priv=ev["trap"]["priv"])
            require(len(fetch) <= 1 and (not fetch or fetch[0][0] == ev["pc"]), "invalid Sail fault fetch")
        else:
            require(ev["trap"] is None or ev["trap"]["priv"] == ev["priv"], "Sail trap privilege disagrees with instruction")
            width = 2 if ev["insn"] & 3 != 3 else 4
            pc = ev["pc"]
            require(fetch == [(pc + i, (ev["insn"] >> (8 * i)) & 0xFFFF) for i in range(0, width, 2)],
                    f"Sail step {len(events)}: fetched bytes disagree with instruction")
        events.append(ev)
    require(events, "empty Sail event stream")
    return events


def sext(value, bits):
    return (value ^ (1 << (bits - 1))) - (1 << (bits - 1))


def jal_target(pc, word):
    imm = ((word >> 31) << 20) | (word & 0xFF000) | ((word >> 9) & 0x800) | ((word >> 20) & 0x7FE)
    return (pc + sext(imm, 21)) & WORD


def branch_target(pc, raw, insn, regs):
    op, fn = insn & 127, (insn >> 12) & 7
    a, b = regs[(insn >> 15) & 31], regs[(insn >> 20) & 31]
    if op == 0x67:
        return (a + sext(insn >> 20, 12)) & (WORD - 1)
    if op == 0x63:
        taken = {0: a == b, 1: a != b, 4: sext(a, 32) < sext(b, 32),
                 5: sext(a, 32) >= sext(b, 32), 6: a < b, 7: a >= b}[fn]
        imm = ((insn >> 31) << 12) | ((insn << 4) & 0x800) | ((insn >> 20) & 0x7E0) | ((insn >> 7) & 0x1E)
        return (pc + (sext(imm, 13) if taken else (2 if raw & 3 != 3 else 4))) & WORD
    raise ValueError("not a conditional or register-indirect transfer")


def register_roles(insn):
    op, fn = insn & 127, (insn >> 12) & 7
    rs1 = op in (0x67, 0x63, 0x13, 0x33, 0x03, 0x23, 0x2F) or op == 0x73 and fn in (1, 2, 3)
    rs2 = op in (0x63, 0x33, 0x23) or op == 0x2F and insn >> 27 != 2
    return (insn >> 15) & 31 if rs1 else 0, (insn >> 20) & 31 if rs2 else 0


def memory_address(insn, regs):
    op = insn & 127
    displacement = insn >> 20 if op == 0x03 else ((insn >> 25) << 5) | ((insn >> 7) & 31) if op == 0x23 else 0
    return (regs[(insn >> 15) & 31] + sext(displacement, 12)) & WORD


def platform_access(cfg, kind, addr, width):
    if addr % width:
        return 4 if kind in (1, 3) else 6
    if cfg['ram_base'] <= addr and addr + width <= cfg['ram_base'] + cfg['ram_bytes']:
        return 0
    timer = {cfg.get('msip_addr'), cfg.get('mtime_addr'), cfg.get('mtimecmp_addr')}
    timer |= {cfg[key] + 4 for key in ('mtime_addr', 'mtimecmp_addr') if key in cfg}
    if kind in (1, 2) and width == 4 and addr in timer:
        return 0
    if kind == 1 and width == 4 and addr == cfg.get('uart_status_addr'):
        return 0
    if kind == 2 and width in (1, 4) and addr == cfg.get('uart_tx_addr'):
        return 0
    return 5 if kind in (1, 3) else 7


def mismatch(index, pc, field, expected, actual):
    return {"event": index, "pc": pc, "field": field, "expected": expected, "actual": actual}


def dut_terminal(ev, tohost):
    return (ev["event_kind"] == 0 and ev["event_mem_valid"] == 1 and
            ev["event_mem_kind"] == 2 and ev["event_mem_addr"] == tohost and
            ev["event_mem_wmask"] == 15 and ev["event_mem_wdata"] != 0)


def compare_case(kv_events, sail_events, cfg, *, bootstrap=None, sail_pending=0, tohost_value=1):
    """Compare only positionally aligned events; never resynchronize after a difference."""
    differences, excluded, notes = [], [], []
    offset = int(bootstrap is not None)
    result = {"mismatches": differences, "exclusions": excluded, "normalizations": notes,
              "events_compared": offset, "retirements_compared": offset, "termination_matched": False}
    if not kv_events or not sail_events:
        differences.append(mismatch(offset, None, "trace.empty", "events on both sides", None))
        return result
    tohost = cfg["test_tohost"]
    dut_regs, sail_regs = [0] * 32, [0] * 32
    dirty, dirty_bytes, dirty_csrs = {}, {}, {}
    dut_csr = CSRBank(SimpleNamespace(**cfg), dict.fromkeys(
        ("timed_events", "mcycle_reads", "minstret_reads", "counter_writes"), 0))
    if bootstrap is not None:
        dut_csr.begin(bootstrap, 0)
        dut_csr.finish(True)
    sail_csr = dict(dut_csr.values)
    initial = cfg.get("sail_guest_initial", {})
    sail_csr[0x300] = initial.get("mstatus", 0)
    sail_csr[0x305] = initial.get("mtvec", cfg["mtvec_reset"])
    sail_csr[0x344] = initial.get("mip", sail_pending)
    compare_base = cfg.get("mtimecmp_addr")
    reset_cmp = ({compare_base, compare_base + 4}
                 if compare_base is not None and initial.get("mtimecmp", 0) == 0 else set())
    first_control_divergence = False
    reservation = None
    for pos, kv in enumerate(kv_events):
        index = offset + pos
        pc, raw = kv["event_pc_before"], kv["event_insn"]
        count_before = len(differences)

        def eq(field, expected, actual):
            if expected != actual:
                differences.append(mismatch(index, pc, field, expected, actual))

        def omit(field, origins):
            excluded.append({"event": index, "pc": pc, "field": field, "sources": sorted(origins)})

        if pos >= len(sail_events):
            eq("trace.sail_exhausted", "aligned event", None)
            break
        sv = sail_events[pos]
        eq("pc", sv["pc"], pc)
        eq("privilege", "M", sv["priv"])
        trap = sv["trap"]
        skind = 0 if trap is None else 2 if trap["cause"] >> 31 else 1
        eq("kind", skind, kv["event_kind"])
        eq("insn.valid", int(sv["insn"] is not None), kv["event_insn_valid"])
        expected_raw = sv["insn"] or 0
        if sv["insn"] is not None and skind == 1 and trap["cause"] == 2 and expected_raw & 31 == 31:
            notes.append({"event": index, "field": "insn", "source": "long-prefix", "sail_raw": expected_raw})
            expected_raw &= 0xFFFF
        eq("insn", expected_raw, raw)
        if len(differences) != count_before:
            break
        if sv["pending"] is not None:
            sail_csr[0x344] = sv["pending"]
        sr, sw = sv["csr_rd"], sv["csr_wr"]
        sail_next = sail_events[pos + 1]["pc"] if pos + 1 < len(sail_events) else None
        if "cycle" in kv:
            dut_csr.begin(kv, 0)
        insn = decompress(raw) if raw & 3 != 3 else raw
        op, fn = insn & 127, (insn >> 12) & 7
        rd, rs1, rs2 = (insn >> 7) & 31, (insn >> 15) & 31, (insn >> 20) & 31
        # Work from decoded source roles, not DUT's claimed register numbers.
        dependent = set()
        if op in (0x13, 0x33, 0x63, 0x67):
            dependent |= dirty.get(rs1, set())
        if op in (0x33, 0x63):
            dependent |= dirty.get(rs2, set())
        rd_sources = dependent if op in (0x13, 0x33) else set()
        csr_op = skind == 0 and op == 0x73 and fn in (1, 2, 3, 5, 6, 7)
        kv_read, kv_write = kv["event_mem_rmask"], kv["event_mem_wmask"]
        expected_kind = 1 if op == 0x03 else 2 if op == 0x23 else 0
        if op == 0x2F:
            expected_kind = {2: 3, 3: 4}.get(insn >> 27, 5)
        if skind != 0 and (trap["cause"] not in (4, 5, 6, 7) or not kv["event_insn_valid"]):
            expected_kind = 0
        eq("mem.valid", int(bool(expected_kind)), kv["event_mem_valid"])
        eq("mem.kind", expected_kind, kv["event_mem_kind"])
        memory_width = (1 << (fn & 3)) if expected_kind in (1, 2) else 4
        address = memory_address(insn, dut_regs) if expected_kind else 0
        if expected_kind:
            eq("mem.kv32_effective_address", address, kv["event_mem_addr"])
            fault = platform_access(cfg, expected_kind, address, memory_width)
            eq("mem.kv32_access_cause", fault, 0 if skind == 0 else kv["event_trap_cause"])
        else:
            eq("mem.inactive_addr", 0, kv["event_mem_addr"])
        if skind == 0:
            eq("trap.inactive_cause", 0, kv["event_trap_cause"])
            eq("trap.inactive_tval", 0, kv["event_trap_tval"])
            eq("insn.kv32_retired_legal", True, mnemonic(insn) not in (None, "ECALL", "EBREAK"))
            for i, reg in enumerate(register_roles(insn), 1):
                eq(f"rs{i}.address", reg, kv[f"event_rs{i}_addr"])
                eq(f"rs{i}.data", dut_regs[reg], kv[f"event_rs{i}_data"])
        eq("csr.valid", int(csr_op), kv["event_csr_valid"])
        for key in ("read", "write"):
            mask = kv_read if key == "read" else kv_write
            lanes = sum(255 << (lane * 8) for lane in range(4) if mask & (1 << lane))
            eq(f"mem.{key}.unused_lanes", 0, kv[f"event_mem_{key[0]}data"] & ~lanes)
        kv_rd = {kv["event_rd_addr"]: kv["event_rd_data"]} if kv["event_rd_write"] else {}
        if not kv_rd:
            eq("rd.inactive_addr", 0, kv["event_rd_addr"])
            eq("rd.inactive_data", 0, kv["event_rd_data"])
        eq("rd.presence", bool(sv["gpr"]), bool(kv_rd))
        eq("rd.address", sorted(sv["gpr"]), sorted(kv_rd))
        for field in ("addr", "read", "write", "rdata", "wdata"):
            if not csr_op or (field == "rdata" and not kv["event_csr_read"]) or (field == "wdata" and not kv["event_csr_write"]):
                eq(f"csr.inactive_{field}", 0, kv[f"event_csr_{field}"])

        if trap is not None:
            eq("trap.cause", trap["cause"], kv["event_trap_cause"])
            eq("trap.tval", trap["tval"], kv["event_trap_tval"])
            eq("trap.gpr", {}, kv_rd)
            eq("trap.mem", [[], 0, 0], [sv["mem"], kv_read, kv_write])
            if expected_kind:
                eq("trap.mem.address", trap["tval"], kv["event_mem_addr"])
            eq("trap.csr.reads", {}, sr)
            eq("trap.csr.writes", [0x300, 0x310, 0x341, 0x342, 0x343], sorted(sw))
            dut_csr.values[0x300] = 0x1800 | ((dut_csr.values[0x300] & 8) << 4)
            dut_csr.values.update({0x341: pc, 0x342: trap["cause"], 0x343: trap["tval"]})
            for addr, field in ((0x341, "mepc"), (0x342, "mcause"), (0x343, "mtval")):
                eq(f"trap.{field}", sw.get(addr), kv[f"event_{field}"])
                dirty_csrs.pop(addr, None)
            eq("trap.mstatus", None if 0x300 not in sw else sw[0x300] | 0x1800, kv["event_mstatus"])
        elif csr_op:
            addr = insn >> 20
            rw = fn & 3 == 1
            read, write = not rw or rd != 0, rw or rs1 != 0
            eq("csr.addr", addr, kv["event_csr_addr"])
            eq("csr.read_intent", int(read), kv["event_csr_read"])
            eq("csr.write_intent", int(write), kv["event_csr_write"])
            eq("csr.sail_write_addresses", [addr] if write else [], sorted(sw))
            eq("csr.sail_read_addresses", [addr] if addr in sr and read else [], sorted(sr))
            require(addr in CSR_ADDRESSES, f"Sail and DUT retired unimplemented KV32 CSR {addr:#x}")
            require(not write or addr >> 10 != 3, f"Sail and DUT wrote read-only CSR {addr:#x}")
            source = rs1 if fn & 4 else dut_regs[rs1]
            source_sail = rs1 if fn & 4 else sail_regs[rs1]
            source_origins = set() if fn & 4 else dirty.get(rs1, set())
            old = kv["event_csr_rdata"]
            old_sail = sr.get(addr, sv["gpr"].get(rd))
            if read and old_sail is None:
                if addr not in COUNTERS:
                    old_sail = sail_csr.get(addr)
                notes.append({"event": index, "field": "csr.rdata", "source": "sail-csr-read-not-logged",
                              "fallback": "tracked Sail CSR" if old_sail is not None else "KV32 counter scoreboard"})
            elif read and addr not in sr:
                notes.append({"event": index, "field": "csr.rdata", "source": "sail-csr-read-not-logged",
                              "fallback": "Sail GPR writeback"})
            origins = dirty_csrs.get(addr, set())
            if read:
                if addr in COUNTERS:
                    origins = {"counter"}
                    if "cycle" in kv:
                        eq("csr.rdata.kv32_contract", dut_csr.read(addr), old)
                elif addr == 0x344:
                    origins = {"mip"}
                    eq("csr.rdata.mip_reserved_bits", 0, old & ~0x888)
                    dut_csr.values[addr] = old
                else:
                    eq("csr.rdata.kv32_contract", dut_csr.read(addr), old)
                if addr == 0x300 and old_sail is not None:
                    eq("csr.rdata", old_sail & ~0x1800, old & ~0x1800)
                    if old != old_sail:
                        origins = origins | {"mstatus-mpp"}
                elif not origins:
                    eq("csr.rdata", old_sail, old)
                if origins:
                    omit("csr.rdata", origins)
                    if old != old_sail:
                        rd_sources = origins
                if rd:
                    eq("rd.csr_data", old, kv_rd.get(rd))
                    eq("rd.sail_csr_data", old_sail, sv["gpr"].get(rd))
            if write:
                candidate = source if rw else old | source if fn & 3 == 2 else old & ~source
                wd = kv["event_csr_wdata"]
                expected_wd = dut_csr.write(addr, candidate)
                eq("csr.wdata.kv32_contract", expected_wd, wd)
                sd = sw.get(addr)
                # An RMW on a counter with rd=x0 does not print Sail's old
                # value. Even then check the operand-controlled bits on Sail.
                if sd is not None and addr in COUNTERS:
                    if rw or old_sail is not None:
                        predicted = source_sail if rw else old_sail | source_sail if fn & 3 == 2 else old_sail & ~source_sail
                        eq("csr.wdata.sail_contract", predicted, sd)
                    else:
                        eq("csr.wdata.sail_operand_bits", source_sail if fn & 3 == 2 else 0, sd & source_sail)
                write_origins = source_origins | (origins if not rw else set())
                if write_origins and addr not in COUNTERS | {0x300, 0x342, 0x344} and (rw or old_sail is not None):
                    candidate_sail = source_sail if rw else old_sail | source_sail if fn & 3 == 2 else old_sail & ~source_sail
                    eq("csr.wdata.sail_contract", csr_normalize(addr, candidate_sail), sd)
                if addr == 0x300 and sd is not None and not write_origins - {"mstatus-mpp"}:
                    eq("csr.wdata", sd & ~0x1800, wd & ~0x1800)
                elif addr == 0x344:
                    omit("csr.wdata", {"mip"})
                elif not write_origins or (rw and addr in COUNTERS and not source_origins):
                    eq("csr.wdata", sd, wd)
                else:
                    omit("csr.wdata", write_origins)
                if write_origins and wd != sd:
                    dirty_csrs[addr] = write_origins
                else:
                    dirty_csrs.pop(addr, None)
        elif raw == 0x30200073:
            eq("mret.transition", ["M", "M"], list(sv["transition"] or ()))
            eq("mret.csr.writes", [0x300, 0x310], sorted(sw))
            dut_csr.values[0x300] = 0x1880 | ((dut_csr.values[0x300] & 0x80) >> 4)
            eq("mret.mstatus", None if 0x300 not in sw else sw[0x300] | 0x1800, kv["event_mstatus"])
        else:
            eq("csr.unexpected_read", {}, sr)
            eq("csr.unexpected_write", {}, sw)
        sail_csr.update(sw)
        if "cycle" in kv:
            dut_csr.finish(skind == 0)

        if trap is not None or raw == 0x30200073:
            reservation = None
        if skind == 0:
            if expected_kind == 3:
                reservation = address
            if expected_kind == 4:
                match = reservation == address
                reservation = None
                eq("mem.sc.kv32_reservation", 15 if match else 0, kv_write)
                if rd:
                    eq("rd.sc.kv32_reservation", int(not match), kv_rd.get(rd))
            if expected_kind in (2, 5) and kv_write and (address & ~3) == reservation:
                reservation = None
            expected_directions = []
            if expected_kind in (1, 3, 5):
                expected_directions.append("RW" if expected_kind == 5 else "R")
            if expected_kind in (2, 5) or (expected_kind == 4 and any(kind == "W-write" for kind, *_ in sv["mem"])):
                expected_directions.append("RW-write" if expected_kind == 5 else "W-write")
            eq("mem.sail_kind", expected_directions, [kind for kind, *_ in sv["mem"]])
            eq("mem.read.presence", any(not kind.endswith("-write") for kind, *_ in sv["mem"]), bool(kv_read))
            eq("mem.write.presence", any(kind.endswith("-write") for kind, *_ in sv["mem"]), bool(kv_write))
            if expected_kind == 4:
                eq("mem.sc.address", memory_address(insn, sail_regs), kv["event_mem_addr"])
                if rd:
                    eq("rd.sc_data", int(not kv_write), kv_rd.get(rd))
                    eq("rd.sail_sc_data", int(not sv["mem"]), sv["gpr"].get(rd))
            if expected_kind:
                width_mask = (1 << (memory_width * 8)) - 1
                shift = 8 * (address & 3)
                lanes = ((1 << memory_width) - 1) << (address & 3)
                eq("mem.kv32_read_mask", lanes if expected_kind in (1, 3, 5) else 0, kv_read)
                if expected_kind != 4:
                    eq("mem.kv32_write_mask", lanes if expected_kind in (2, 5) else 0, kv_write)
                if expected_kind == 2 or (expected_kind == 4 and kv_write):
                    eq("mem.write.kv32_operand", (dut_regs[rs2] & width_mask) << shift, kv["event_mem_wdata"])
                if expected_kind in (1, 3, 5) and rd:
                    val = (kv["event_mem_rdata"] >> shift) & width_mask
                    if expected_kind == 1 and fn < 4:
                        val = sext(val, memory_width * 8) & WORD
                    eq("rd.load_data", val, kv_rd.get(rd))
            read_sources = set()
            amo_old = None
            for kind, address, width, sv_data in sv["mem"]:
                write = kind.endswith("-write")
                mode = "write" if write else "read"
                mask = kv_write if write else kv_read
                lane = address & 3
                eq(f"mem.{mode}.address", address, kv["event_mem_addr"])
                if expected_kind:
                    eq(f"mem.{mode}.sail_effective_address", memory_address(insn, sail_regs), address)
                eq(f"mem.{mode}.width", memory_width, width)
                eq(f"mem.{mode}.mask", ((1 << width) - 1) << lane, mask)
                if expected_kind not in (1, 2, 3, 4, 5) or kv["event_mem_addr"] != address or not mask:
                    continue
                value = kv[f"event_mem_{mode[0]}data"] >> (lane * 8)
                in_ram = cfg["ram_base"] <= address and address + width <= cfg["ram_base"] + cfg["ram_bytes"]
                width_mask = (1 << (width * 8)) - 1
                if write and expected_kind in (2, 4):
                    eq("mem.write.kv32_operand", dut_regs[rs2] & width_mask, value)
                    eq("mem.write.sail_operand", sail_regs[rs2] & width_mask, sv_data)
                if expected_kind == 5 and not write:
                    amo_old = (value, sv_data)
                if write and expected_kind == 5 and amo_old is not None:
                    eq("mem.write.kv32_amo", amo_value(mnemonic(insn), amo_old[0], dut_regs[rs2]), value)
                    eq("mem.write.sail_amo", amo_value(mnemonic(insn), amo_old[1], sail_regs[rs2]), sv_data)
                if not write and width == 4 and address == cfg.get("uart_status_addr") and not in_ram:
                    eq("mem.read.uart_status_contract", [0, 0], [value & ~1, sv_data & ~1])
                if not write and rd:
                    signed = expected_kind == 1 and fn < 4
                    extend = lambda data: (sext(data, width * 8) & WORD) if signed else data
                    eq("rd.load_data", extend(value), kv_rd.get(rd))
                    eq("rd.sail_load_data", extend(sv_data), sv["gpr"].get(rd))
                for byte in range(width):
                    loc = address + byte
                    pair = ((value >> (8 * byte)) & 255, (sv_data >> (8 * byte)) & 255)
                    prior = dirty_bytes.get(loc)
                    byte_field = f"mem.{mode}.data[{byte}]"
                    if not write and in_ram and prior:
                        origins, old_pair = prior
                        eq(byte_field + ".replay", list(old_pair), list(pair))
                    elif not write and not in_ram and width == 4 and address in (cfg.get("mtime_addr"), cfg.get("mtime_addr", -8) + 4):
                        origins = {"mtime"}
                    elif not write and not in_ram and width == 4 and address == cfg.get("uart_status_addr"):
                        origins = {"uart-status"}
                    elif not write and not in_ram and width == 4 and address in reset_cmp:
                        origins = {"mtimecmp-reset"}
                        eq(byte_field + ".reset", [255, 0], list(pair))
                    elif write and address != tohost:
                        origins = dirty.get(rs2, set()) | (read_sources if expected_kind == 5 else set())
                    else:
                        origins = set()
                    if origins and pair[0] != pair[1]:
                        omit(byte_field, origins)
                        if write and in_ram:
                            dirty_bytes[loc] = (origins, pair)
                        if not write:
                            read_sources |= origins
                    else:
                        eq(byte_field, pair[1], pair[0])
                        if write and in_ram:
                            dirty_bytes.pop(loc, None)
                if write:
                    reset_cmp.discard(address)
            if expected_kind in (1, 3, 5):
                rd_sources = read_sources

        if skind == 0 and rd_sources and op in (0x13, 0x33) and rd:
            alu_op = mnemonic(insn)
            def value(regs):
                operand = regs[rs2] if op == 0x33 else sext(insn >> 20, 12)
                return alu_value(alu_op, regs[rs1], operand)
            eq("rd.dependent_kv32", value(dut_regs), kv_rd.get(rd))
            eq("rd.dependent_sail", value(sail_regs), sv["gpr"].get(rd))
        for reg in sorted(set(kv_rd) & set(sv["gpr"])):
            a, b = kv_rd[reg], sv["gpr"][reg]
            if rd_sources and a != b:
                omit(f"rd.data.x{reg}", rd_sources)
                dirty[reg] = rd_sources
            else:
                eq(f"rd.data.x{reg}", b, a)
                dirty.pop(reg, None)
        for addr, field in ((0x300, "mstatus"), (0x341, "mepc"), (0x342, "mcause"), (0x343, "mtval")):
            eq(f"snapshot.{field}.kv32_contract", dut_csr.values[addr], kv[f"event_{field}"])

        kv_end = dut_terminal(kv, tohost)
        sail_end = next((data for kind, addr, width, data in sv["mem"]
                         if kind == "W-write" and addr == tohost and width == 4 and data), None)
        eq("termination.presence", sail_end is not None, kv_end)
        next_dut = next_sail = (pc + (2 if raw & 3 != 3 else 4)) & WORD
        if trap is not None:
            next_dut = dut_csr.values[0x305] & ~3
            next_sail = sail_csr[0x305] & ~3
        elif raw == 0x30200073:
            next_dut, next_sail = dut_csr.values[0x341], sail_csr[0x341]
        elif op == 0x6F:
            next_dut = next_sail = jal_target(pc, insn)
        elif op == 0x67 and fn == 0 or op == 0x63 and fn in (0, 1, 4, 5, 6, 7):
            next_dut = branch_target(pc, raw, insn, dut_regs)
            next_sail = branch_target(pc, raw, insn, sail_regs)
        if skind == 0 and op in (0x6F, 0x67):
            link = {rd: (pc + (2 if raw & 3 != 3 else 4)) & WORD} if rd else {}
            eq("rd.kv32_link", link, kv_rd)
            eq("rd.sail_link", link, sv["gpr"])
        eq("pc_after.kv32_contract", next_dut, kv["event_pc_after"])
        if sail_next is not None:
            eq("pc_after.sail_contract", next_sail, sail_next)
        if kv_end:
            eq("termination.final_dut_event", True, pos == len(kv_events) - 1)
            eq("termination.dut_value", tohost_value, kv["event_mem_wdata"])
            eq("termination.sail_value", tohost_value, sail_end)
            result["termination_matched"] = len(differences) == count_before
        elif sail_next is not None and sail_next != kv["event_pc_after"]:
            if skind == 0 and dependent and op in (0x63, 0x67) and not differences:
                result["first_incomparable"] = {"event": index, "pc": pc, "field": "pc_after",
                                                "kv32": kv["event_pc_after"], "sail": sail_next,
                                                "sources": sorted(dependent)}
                first_control_divergence = True
            else:
                eq("pc_after", sail_next, kv["event_pc_after"])
        result["events_compared"] += 1
        result["retirements_compared"] += int(skind == 0)
        if result["termination_matched"] or first_control_divergence:
            break
        for reg, value in kv_rd.items():
            dut_regs[reg] = value
        for reg, value in sv["gpr"].items():
            sail_regs[reg] = value
    if not result["termination_matched"] and not first_control_divergence:
        differences.append(mismatch(result["events_compared"], None, "termination.missing",
                                    "shared nonzero tohost store", None))
    return result


def encode_jal(dest, pc):
    imm = dest - pc
    require(imm % 2 == 0 and -(1 << 20) <= imm < (1 << 20), "ELF bootstrap JAL out of range")
    return (((imm >> 20) & 1) << 31) | (((imm >> 1) & 1023) << 21) | \
           (((imm >> 11) & 1) << 20) | (((imm >> 12) & 255) << 12) | 0x6F


def prepend_mtvec_stub(elf, output, cfg):
    """Historical bootstrap fixture only; this mutates the input image and is not used by replay."""
    data = bytearray(elf.read_bytes())
    require(data[:6] == b"\x7fELF\x01\x01", "bootstrap requires a little-endian RV32 ELF")
    reset = cfg["reset_pc"]
    require(struct.unpack_from("<I", data, 24)[0] == reset, "ELF entry does not match reset PC")
    off = struct.unpack_from("<I", data, 28)[0]
    size, count = struct.unpack_from("<HH", data, 42)
    require(size >= 32 and off + count * size <= len(data), "invalid ELF PHDR table")
    stub = cfg["ram_base"] + cfg["ram_bytes"] - 32
    loads = [struct.unpack_from("<8I", data, off + i * size) for i in range(count)]
    loads = [p for p in loads if p[0] == 1]
    require(all(p[1] + p[4] <= len(data) and p[4] <= p[5] and
                (p[2] + p[5] <= stub or p[2] >= stub + 20) for p in loads),
            "invalid ELF segment or overlap with Sail bootstrap")
    sites = [p[1] + reset - p[2] for p in loads if p[2] <= reset and reset + 4 <= p[2] + p[4]]
    require(len(sites) == 1, "ELF reset instruction must be file-backed exactly once")
    original = struct.unpack_from("<I", data, sites[0])[0]
    require(original & 0xFFF == 0x6F, "ELF reset instruction is not a GPR-free JAL")
    target = jal_target(reset, original)
    mtvec = cfg["mtvec_reset"]
    hi = (mtvec + 0x800) & 0xFFFFF000
    lo = (mtvec - hi) & 0xFFF
    words = (hi | 0xFB7, (lo << 20) | 0xF8F93, 0x305F9073, 0x00000F93, encode_jal(target, stub + 16))
    header = struct.pack("<8I", 1, len(data), stub, stub, 20, 20, 5, 4).ljust(size, b"\0")
    table_end = off + count * size
    data.extend(struct.pack("<5I", *words))
    # Relocate headers rather than overwriting possibly occupied padding/sections.
    new_table = len(data)
    data.extend(data[off:table_end] + header)
    struct.pack_into("<I", data, 28, new_table)
    struct.pack_into("<H", data, 44, count + 1)
    struct.pack_into("<I", data, sites[0], encode_jal(stub, reset))
    output.write_bytes(data)
    return original, target, [(reset, encode_jal(stub, reset)), *((stub + 4*i, word) for i, word in enumerate(words))]


def check_bootstrap(kv, sv, boot, cfg):
    original, target, stub = boot
    reset = cfg["reset_pc"]
    require(len(kv) > 1 and len(sv) > len(stub), "trace truncated before bootstrap completes")
    require((kv[0]["event_pc_before"], kv[0]["event_kind"], kv[0]["event_insn_valid"], kv[0]["event_insn"],
             kv[0]["event_pc_after"]) == (reset, 0, 1, original, target) and
            not any(kv[0]["event_" + field] for field in (
                "rd_write", "rd_addr", "rd_data", "mem_valid", "mem_addr", "mem_kind", "mem_rmask", "mem_wmask",
                "mem_rdata", "mem_wdata", "csr_valid", "csr_addr", "csr_read", "csr_write", "csr_rdata", "csr_wdata",
                "trap_cause", "trap_tval", "mepc", "mcause", "mtval")) and kv[0]["event_mstatus"] == 0x1800,
            "DUT reset JAL identity/effects mismatch")
    mtvec = cfg["mtvec_reset"]
    for i, ((pc, word), event) in enumerate(zip(stub, sv)):
        gpr = {31: {1: stub[1][1] & 0xFFFFF000, 2: mtvec, 4: 0}[i]} if i in (1, 2, 4) else {}
        require((event["pc"], event["insn"], event["priv"], event["trap"], event["gpr"],
                 event["csr_wr"], event["csr_rd"], event["mem"]) ==
                (pc, word, "M", None, gpr, {0x305: mtvec} if i == 3 else {}, {}, []),
                f"Sail bootstrap step {i} mismatch")
    require(sv[len(stub)]["pc"] == target == kv[1]["event_pc_before"], "bootstrap target/start mismatch")


def guest_image(elf, cfg):
    """Check the unmodified ELF's shared Sail/KV32 load contract and record its image."""
    from hashlib import sha256 as digest

    data = elf.read_bytes()
    require(len(data) >= 52 and data[:7] == b"\x7fELF\x01\x01\x01", "Sail guest must be a little-endian RV32 ELF")
    typ, machine, version, entry, off, _, flags, ehsize, size, count, *_ = struct.unpack_from("<HHIIIIIHHHHHH", data, 16)
    require((typ, machine, version, entry, ehsize, size) == (2, 243, 1, cfg["reset_pc"], 52, 32) and
            flags & ~1 == 0 and 0 < count < 0xffff and 52 <= off <= len(data) - count * size,
            "invalid Sail guest ELF identity, entry or program header table")
    bounds = (cfg["ram_base"], cfg["ram_base"] + cfg["ram_bytes"])
    image, spans, executable_entry = [], [], False
    for i in range(count):
        kind, pos, address, physical, filesz, memsz, perms, align = struct.unpack_from("<8I", data, off + i * size)
        require(kind not in (2, 3), "dynamic/interpreted Sail guest is unsupported")
        if kind != 1:
            continue
        require(pos + filesz <= len(data) and filesz <= memsz and address == physical and
                bounds[0] <= address <= address + memsz <= bounds[1] and perms & ~7 == 0 and
                (align <= 1 or (align & (align - 1) == 0 and address % align == pos % align)),
                f"Sail guest PT_LOAD {i} has invalid extent, address, alignment or flags")
        if memsz:
            require(all(end <= address or address + memsz <= start for start, end in spans),
                    "overlapping Sail guest PT_LOAD including BSS")
            spans.append((address, address + memsz))
        content = data[pos:pos + filesz]
        if perms & 1 and address <= entry and entry + 2 <= address + filesz:
            parcel = int.from_bytes(content[entry - address:entry - address + 2], "little")
            executable_entry = (parcel & 3 != 3 or parcel & 31 == 31 or entry + 4 <= address + filesz)
        # The zero fill is part of the load image, not just a header assertion.
        loaded = digest(content)
        left = memsz - filesz
        zeros = bytes(min(4096, left))
        while left:
            size_zero = min(len(zeros), left)
            loaded.update(zeros[:size_zero])
            left -= size_zero
        image.append(dict(index=i, address=address, offset=pos, filesz=filesz, memsz=memsz,
                          flags=perms, alignment=align, loaded_sha256=loaded.hexdigest()))
    require(executable_entry, "Sail guest entry is not file-backed executable code")
    return dict(sha256=digest(data).hexdigest(), entry=entry, flags=flags, load_segments=image)


def prepare_sail_config(base, override, cfg):
    from copy import deepcopy

    def merge(target, changes):
        for key, value in changes.items():
            if isinstance(value, dict):
                merge(target[key], value)
            else:
                require(key in target, f"unknown Sail override key {key}")
                target[key] = value

    model = deepcopy(base)
    merge(model, override)
    require(model["base"]["xlen"] == 32, "Sail config must be RV32")
    require(not any(model["extensions"][mode][key] for mode in ("U", "S", "H")
                    for key in ("supported", "mutable_misa")), "Gate Sail replay requires M-only config")
    regions = model["memory"]["regions"]
    ram_base, ram_bytes = cfg["ram_base"], cfg["ram_bytes"]

    def field(region, key):
        return int(region[key]["value"], 0)

    ram = [r for r in regions if field(r, "base") == ram_base]
    require(len(ram) == 1 and ram[0]["attributes"]["mem_type"] == "MainMemory", "Sail RAM map disagrees with DUT config")
    ram[0]["size"]["value"] = hex(ram_bytes)
    if not cfg["mtvec_reset"]:
        return model, model, None
    # Keep the original PMA at the RAM boundary for below-RAM probes.
    page, end = ram_base - 8192, ram_base - 4096
    require(page >= 0 and page % 4096 == 0, "Sail startup needs a page-aligned guard region outside DUT RAM")
    clint = model["platform"]["clint"]
    require(clint["supported"] and clint["size"] >= 0xc000 and model["platform"]["hartid"] == 0 and
            (cfg["msip_addr"], cfg["mtimecmp_addr"], cfg["mtime_addr"]) ==
            (clint["base"], clint["base"] + 0x4000, clint["base"] + 0xbff8),
            "Sail startup requires the conventional hart 0 CLINT map")
    guarded = deepcopy(model)
    guarded_regions = guarded["memory"]["regions"]
    candidates = [r for r in guarded_regions if field(r, "base") < end and
                  field(r, "base") + field(r, "size") > page]
    require(len(candidates) == 1, "Sail startup needs a single wholly denied PMA page below RAM")
    denied = candidates[0]
    denied_base, denied_end = field(denied, "base"), field(denied, "base") + field(denied, "size")
    require(denied_base <= page and end <= denied_end and denied["attributes"]["mem_type"] == "IOMemory" and
            not any(denied["attributes"][access] for access in ("readable", "writable", "executable")),
            "Sail startup page overlaps an existing accessible PMA region")
    for addr in (cfg.get("uart_tx_addr"), cfg.get("uart_status_addr"), cfg.get("msip_addr"),
                 cfg.get("mtime_addr"), cfg.get("mtimecmp_addr"), cfg["test_tohost"]):
        require(addr is None or addr + 8 <= page or addr >= end, "Sail startup page overlaps DUT MMIO")
    boot_region = deepcopy(denied)
    boot_region["base"]["value"], boot_region["size"]["value"] = hex(page), hex(end - page)
    boot_region["attributes"]["executable"] = True
    boot_region["include_in_device_tree"] = False
    i = guarded_regions.index(denied)
    replacement = []
    if denied_base < page:
        before = deepcopy(denied)
        before["size"]["value"] = hex(page - denied_base)
        replacement.append(before)
    replacement.append(boot_region)
    if end < denied_end:
        after = deepcopy(denied)
        after["base"]["value"], after["size"]["value"] = hex(end), hex(denied_end - end)
        replacement.append(after)
    guarded_regions[i:i + 1] = replacement
    return model, guarded, (page, end)


def write_sail_startup(output, cfg, window):
    """Sail uses the first ELF entry, then loads the original guest as a distinct ELF."""
    mtvec, cmp = cfg["mtvec_reset"], cfg["mtimecmp_addr"]
    hi = (mtvec + 0x800) & 0xFFFFF000
    lo = (mtvec - hi) & 0xFFF
    require(cmp & 0xfff == 0, "Sail CLINT compare base is not page aligned")
    # Keep MIE clear; set both compare halves before the guest can enable MTIE.
    # mstatus WARL canonicalizes MPP to M in the M-only configuration.
    instructions = (
        (hi | 0xFB7, {31: hi}, {}, []), ((lo << 20) | 0xF8F93, {31: mtvec}, {}, []),
        (0x305F9073, {}, {0x305: mtvec}, []), (0x30001073, {}, {0x300: 0x1800}, []),
        (cmp | 0xFB7, {31: cmp}, {}, []), (0xFFF00F13, {30: WORD}, {}, []),
        (0x01EFA023, {}, {}, [("W-write", cmp, 4, WORD)]),
        (0x01EFA223, {}, {}, [("W-write", cmp + 4, 4, WORD)]),
        (0x00000F13, {30: 0}, {}, []), (0x00000F93, {31: 0}, {}, []),
        (encode_jal(cfg["reset_pc"], window[1] - 4), {}, {}, []),
    )
    entry = window[1] - 4 * len(instructions)
    require(entry >= window[0], "Sail startup does not fit in guard page")
    header = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01" + bytes(9), 2, 243, 1, entry,
                         52, 0, 0, 52, 32, 1, 0, 0, 0)
    body = struct.pack(f"<{len(instructions)}I", *(word for word, *_ in instructions))
    phdr = struct.pack("<8I", 1, 84, entry, entry, len(body), len(body), 1, 4)
    output.write_bytes(header + phdr + body)
    return [(entry + 4 * i, *fields) for i, fields in enumerate(instructions)]


def check_sail_startup(events, startup, cfg):
    require(len(events) > len(startup), "Sail trace exhausted before original ELF entry")
    prefix = events[:len(startup)]
    for i, ((pc, word, gpr, csr, mem), event) in enumerate(zip(startup, prefix)):
        require((event["pc"], event["insn"], event["priv"], event["trap"], event["gpr"],
                 event["csr_wr"], event["csr_rd"], event["mem"], event["transition"]) ==
                (pc, word, "M", None, gpr, csr, {}, mem, None), f"Sail startup step {i} effect mismatch")
    require(events[len(startup)]["pc"] == cfg["reset_pc"], "Sail startup did not enter original ELF at reset PC")
    pending = next((e["pending"] for e in reversed(prefix) if e["pending"] is not None), None)
    require(pending == 0, "Sail startup did not show the initial interrupt levels cleared")
    return events[len(startup):], pending


def startup_page_overlap(kv_events, sail_events, window, tohost):
    """Fail closed on architectural consumption of the differently mapped PMA page."""
    def check(side, index, pc, kind, address, width):
        if address < window[1] and address + width > window[0]:
            return dict(side=side, event=index, pc=pc, access=kind, address=address, width=width,
                        overlap=[max(address, window[0]), min(address + width, window[1])])

    def decode_memory(raw):
        insn = decompress(raw) if raw & 3 != 3 else raw
        op, fn = insn & 127, (insn >> 12) & 7
        if op == 0x2f and fn == 2:
            return insn, 4
        if op in (0x03, 0x23) and (fn & 3) < 3:
            return insn, 1 << (fn & 3)
        return insn, 0

    for i, ev in enumerate(kv_events):
        pc, raw = ev["event_pc_before"], ev["event_insn"]
        cause = ev["event_trap_cause"]
        checks = []
        if ev["event_insn_valid"]:
            checks.append(("fetch", pc, 4 if raw & 3 == 3 and raw & 31 != 31 else 2))
        elif cause == 1 and ev["event_kind"] == 1:
            checks.extend((("fetch", pc, 2), ("fetch fault", ev["event_trap_tval"], 2)))
        if ev["event_mem_valid"]:
            checks.append(("data", ev["event_mem_addr"], decode_memory(raw)[1] or 1))
        for access in checks:
            if hit := check("kv32", i, pc, *access):
                return hit
        if dut_terminal(ev, tohost):
            break
    regs = [0] * 32
    for i, ev in enumerate(sail_events):
        pc, raw, trap = ev["pc"], ev["insn"], ev["trap"]
        checks = []
        if raw is not None:
            checks.append(("fetch", pc, 4 if raw & 3 == 3 else 2))
            insn, width = decode_memory(raw)
            if width:
                # A failed SC may have no logged memory records.
                checks.append(("data", memory_address(insn, regs), width))
        elif trap and trap["cause"] == 1:
            checks.extend((("fetch", pc, 2), ("fetch fault", trap["tval"], 2)))
        terminal = False
        for kind, address, width, value in ev["mem"]:
            checks.append((kind, address, width))
            terminal |= (trap is None and kind == "W-write" and address == tohost and width == 4 and value != 0)
        for access in checks:
            if hit := check("sail", i, pc, *access):
                return hit
        if terminal:
            break
        for reg, value in ev["gpr"].items():
            regs[reg] = value
    return None


def read_kv32_events(path, summary, cfg):
    text = path.read_text()
    require(text.endswith("\n"), "DUT trace empty or lacks final JSONL delimiter")
    counts = [0, 0, 0]
    events = []
    flags = ("valid", "insn_valid", "rd_write", "mem_valid", "csr_valid", "csr_read", "csr_write")
    fields = {"kind": 2, "pc_before": WORD, "pc_after": WORD, "insn": WORD, "rd_addr": 31,
              "rd_data": WORD, "mem_kind": 5, "mem_addr": WORD, "mem_rmask": 15, "mem_wmask": 15,
              "mem_rdata": WORD, "mem_wdata": WORD, "csr_addr": 4095, "csr_rdata": WORD, "csr_wdata": WORD,
              "trap_cause": WORD, "trap_tval": WORD, "mstatus": WORD, "mepc": WORD, "mcause": WORD, "mtval": WORD,
              **dict.fromkeys(flags, 1)}
    for index, line in enumerate(text.splitlines()):
        event = json.loads(line, object_pairs_hook=unique_object)
        for field, maximum in fields.items():
            key = "event_" + field
            require(type(event.get(key)) is int and 0 <= event[key] <= maximum, f"DUT event {index}: invalid {key}")
        require(all(type(event.get(k)) is int for k in ("event_order", "epoch", "epoch_start_cycle", "cycle")) and
                event["event_valid"] == 1 and event["event_order"] == index and event["epoch"] == 0,
                f"DUT event {index}: invalid validity/order/epoch")
        require(event["epoch_start_cycle"] == summary["reset_cycles"] and
                0 < event["epoch_start_cycle"] < event["cycle"] <= summary["cycles"],
                f"DUT event {index}: invalid cycle or epoch start (must equal --reset-cycles)")
        if events:
            require(event["cycle"] > events[-1]["cycle"] and event["epoch_start_cycle"] == events[0]["epoch_start_cycle"],
                    f"DUT event {index}: nonmonotonic cycle or reset epoch")
            require(event["event_pc_before"] == events[-1]["event_pc_after"], f"DUT event {index}: discontinuous PC chain")
        events.append(event)
        counts[event["event_kind"]] += 1
    require(events, "no DUT events")
    require(counts == [summary[key] for key in ("retirements", "exceptions", "interrupts")],
            f"DUT summary/trace event counts disagree: observed {counts}")
    require(events[0]["event_pc_before"] == cfg["reset_pc"], "DUT trace does not start at reset PC")
    tohost = cfg["test_tohost"]
    require(dut_terminal(events[-1], tohost) and events[-1]["event_mem_wdata"] == summary["tohost_value"] and
            not any(dut_terminal(ev, tohost) for ev in events[:-1]), "DUT trace does not end at its unique matching tohost store")
    return events


def load_deviations(path):
    data = json.loads(path.read_text())
    require(data.get("schema_version") == 2, "unsupported Sail deviation schema")
    deviations = {}
    for entry in data["deviations"]:
        require(set(entry) == {"name", "elf_sha256", "class", "reason", "spec", "signature", "derived"},
                "invalid Sail deviation record")
        require(entry["name"] not in deviations and re.fullmatch(r"[0-9a-f]{64}", entry["elf_sha256"]) and
                all(isinstance(entry[key], str) and entry[key] for key in ("name", "class", "reason", "spec")) and
                isinstance(entry["derived"], list), "invalid Sail deviation identity/scope")
        for item in [entry["signature"], *entry["derived"]]:
            require(set(item) == {"event", "pc", "field", "expected", "actual"} and
                    type(item["event"]) is int and item["event"] >= 0 and
                    type(item["pc"]) is int and 0 <= item["pc"] <= WORD and
                    isinstance(item["field"], str) and item["field"] and item["expected"] != item["actual"] and
                    not item["field"].startswith(("termination", "trace", "privilege", "pc", "insn", "kind")),
                    "invalid Sail deviation mismatch")
        deviations[entry["name"]] = entry
    return deviations


def classify(result, entry):
    if entry is not None:
        if result.get("error") or result.get("first_incomparable") or not result.get("termination_matched"):
            result.update(status="fail", deviation_review="listed deviation did not complete comparison")
        elif (result["name"] == entry["name"] and result["elf_sha256"] == entry["elf_sha256"] and
              result["mismatches"] == [entry["signature"], *entry["derived"]]):
            result.update(status="xfail", deviation_class=entry["class"], deviation_reason=entry["reason"])
        else:
            result.update(status="fail", deviation_review=("unexpected pass" if not result["mismatches"] else
                                                             "ELF or structured signature changed"))
    elif result.get("error") or result.get("mismatches"):
        result["status"] = "fail"
    elif result.get("first_incomparable") or (result.get("exclusions") and result.get("termination_matched")):
        result["status"] = "partial"
    else:
        result["status"] = "pass" if result.get("termination_matched") else "fail"
    return result


def replay_sail(sail, config, elfs, stem, inst_limit, timeout, evidence):
    log = stem.with_name(stem.name + ".sail.log")
    console = stem.with_name(stem.name + ".sail.console")
    command = [str(sail), "--config", str(config), *map(str, elfs), "--trace-instr", "--trace-reg", "--trace-mem",
               "--trace-csr", "--trace-exception", "--trace-interrupt", "--trace-step", "--trace-output", str(log),
               "--inst-limit", str(inst_limit), "--disable-trap-loop-detection"]
    evidence.update(command=command, sail_trace=str(log), sail_console=str(console))
    completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    evidence["sail_returncode"] = completed.returncode
    console.write_text(completed.stdout + completed.stderr)
    require(completed.returncode == 0, f"Sail process exit {completed.returncode}: {completed.stderr.strip()[-300:]}")
    sail_events = parse_sail(log)
    evidence.update(sail_events=len(sail_events), sail_trace_sha256=sha256(log))
    return sail_events


def run_case(sail, config, case, run_dir, timeout, cfg, deviation=None, *, startup=None):
    name = case["name"]
    directory = Path(case["directory"])
    result = {"name": name, "status": "fail", "directory": str(directory)}
    start = time.monotonic()
    try:
        summary = read_json(directory / "summary.json")
        require(summary == case["summary"], "DUT summary differs from recorded summary")
        require(summary["pipeline_version"] == 2 and summary["exit_status"] == case["returncode"],
                "DUT pipeline version or process status mismatch")
        if summary["resets"] or summary["fault"] or summary["irq_start"] is not None:
            result.update(status="skip", reason=EXCLUSIONS["stimulus"])
            return result
        value = summary["tohost_value"]
        expected_outcome = ("pass", 0) if value == 1 else ("fail", 1)
        require(type(value) is int and 0 < value <= WORD and
                (summary["outcome"], summary["exit_status"]) == expected_outcome,
                "DUT terminal outcome/process/tohost mismatch")
        require(summary["test_tohost"] == cfg["test_tohost"], "DUT tohost address disagrees with config")
        trace = directory / "trace.jsonl"
        elf = directory / "program.elf"
        result["elf_sha256"] = sha256(elf)
        kv_events = read_kv32_events(trace, summary, cfg)
        require(not cfg["mtvec_reset"] or startup, "missing checked Sail startup configuration")
        result.update(sail_elf_sha256=result["elf_sha256"], dut_events=len(kv_events))
        elfs = [elf]
        stub_steps, pending = 0, 0
        if startup:
            boot_elf, prefix, window, original_config = startup
            result["sail_guest_image"] = guest_image(elf, cfg)
            require(result["sail_guest_image"]["sha256"] == result["elf_sha256"], "guest ELF changed during verification")
            elfs.insert(0, boot_elf)
            stub_steps = len(prefix)
        result["sail_bootstrap_steps"] = stub_steps
        inst_limit = len(kv_events) * 4 + 64
        sail_events = replay_sail(sail, config, elfs, run_dir / name, inst_limit + stub_steps, timeout, result)
        require(sha256(elf) == result["elf_sha256"], "guest ELF changed during Sail execution")
        compare_cfg = cfg
        if startup:
            sail_events, pending = check_sail_startup(sail_events, prefix, cfg)
            initial = {"mstatus": 0x1800, "mtvec": cfg["mtvec_reset"], "mip": pending,
                       "mtimecmp": 0xFFFFFFFFFFFFFFFF}
            result["sail_guest_initial"] = initial
            compare_cfg = dict(cfg, sail_guest_initial=initial)
            if overlap := startup_page_overlap(kv_events, sail_events, window, cfg["test_tohost"]):
                result["sail_startup_overlap"] = overlap
                # The original-only replay preserves the input map, but starts
                # with Sail's own reset CSRs and cannot redeem this comparison.
                diagnostic = result["sail_original_replay"] = {"sail_elf_sha256": result["elf_sha256"],
                    "reset_differences": {"mstatus": 0, "mtvec": 0, "mtimecmp": 0}}
                try:
                    diagnostic_dir = run_dir / "original-only"
                    diagnostic_dir.mkdir(exist_ok=True)
                    original = replay_sail(sail, original_config, [elf], diagnostic_dir / name,
                                           inst_limit, timeout, diagnostic)
                    require(sha256(elf) == result["elf_sha256"], "guest ELF changed during original replay")
                    diagnostic.update(compare_case(kv_events, original, dict(cfg, sail_guest_initial={
                        "mstatus": 0, "mtvec": 0, "mtimecmp": 0}), tohost_value=value))
                except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
                    diagnostic["error"] = str(error)
                raise ValueError(f"Sail startup input not equivalent: {overlap}")
        require(sail_events[0]["pc"] == cfg["reset_pc"], "Sail trace does not start at reset PC")
        result.update(compare_case(kv_events, sail_events, compare_cfg, sail_pending=pending, tohost_value=value))
        if result["termination_matched"]:
            result["sail_tail_events"] = len(sail_events) - result["events_compared"]
    except subprocess.TimeoutExpired:
        result["error"] = f"Sail timeout after {timeout}s"
    except (OSError, ValueError, KeyError, TypeError, struct.error, RuntimeError) as error:
        result["error"] = str(error)
    finally:
        result["elapsed_seconds"] = round(time.monotonic() - start, 3)
    return classify(result, deviation)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True, help="run_tests.py results.json")
    parser.add_argument("--sail", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=DEFAULT_SAIL_CONFIG, help="base Sail ISA configuration")
    parser.add_argument("--replay-override", type=Path, default=ROOT / "config" / "sail-gate-override.json",
                        help="dedicated platform override for direct Sail replay (not ACT)")
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--filter", default="")
    parser.add_argument("--limit", type=int, default=0, help="max cases (0 = all)")
    args = parser.parse_args()
    build_dir = args.build_dir.resolve()
    if build_dir != ROOT / "build" and ROOT / "build" not in build_dir.parents:
        parser.error("--build-dir must be under the repository's build/ directory")
    if args.limit < 0 or args.jobs < 1 or args.timeout <= 0:
        parser.error("invalid --limit, --jobs or --timeout")
    try:
        report = load_regression_results(args.results, build_dir=build_dir)
        cfg = report["config"]
        deviations = load_deviations(DEVIATIONS_PATH)
        cases, unselected, names = [], [], set()
        for case in report["cases"]:
            name = case["name"]
            require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) and name not in names,
                    f"invalid or duplicate DUT case name: {name!r}")
            names.add(name)
            if args.filter not in name:
                reason = "filter"
            elif (case["status"] != "pass" or "directory" not in case or name.startswith(("cli_", "watchdog")) or
                  (name.startswith("elf_") and case.get("returncode") not in (0, 1))):
                reason = "not a completed architectural fixture"
            elif (name.startswith("calibration_") and name.endswith("_prefix") and case["returncode"] == 3 and
                  case["summary"]["outcome"] == "timeout" and case["summary"]["tohost_value"] == 0):
                reason = "intentional request calibration prefix; not expected to reach tohost"
            elif args.limit and len(cases) >= args.limit:
                reason = "limit"
            else:
                cases.append(case)
                continue
            unselected.append({"name": name, "reason": reason})
        require(cases, "no comparable cases in results.json")
        base_json, override_json = args.config.read_text(), args.replay_override.read_text()
        original_cfg, sail_cfg, window = prepare_sail_config(json.loads(base_json), json.loads(override_json), cfg)
        sail = args.sail.resolve()
        sail_hash = sha256(sail)
        version = subprocess.run([str(sail), "--version"], check=True, text=True, capture_output=True, timeout=args.timeout)
        require(version.stdout.strip() == "0.16", "Sail text parser requires Sail 0.16")
        build_dir.mkdir(parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="sail-diff-", dir=build_dir))
        config_path = run_dir / "sail.json"
        config_path.write_text(json.dumps(sail_cfg, indent=2) + "\n")
        startup = None
        model_inputs = {"base_config_sha256": sha256(args.config), "replay_override_sha256": sha256(args.replay_override)}
        if window:
            original_path = run_dir / "sail-original.json"
            original_path.write_text(json.dumps(original_cfg, indent=2) + "\n")
            for candidate in (config_path, original_path):
                validation = subprocess.run([str(sail), "--config", str(candidate), "--validate-config"],
                                            text=True, capture_output=True, timeout=args.timeout, check=False)
                require(validation.returncode == 0, f"Sail rejected {candidate}: {validation.stdout}{validation.stderr}")
            build_info = subprocess.run([str(sail), "--build-info"], check=True, text=True,
                                        capture_output=True, timeout=args.timeout)
            boot_elf = run_dir / "sail-startup.elf"
            prefix = write_sail_startup(boot_elf, cfg, window)
            startup = (boot_elf, prefix, window, original_path)
            model_inputs.update(build_info=build_info.stdout.strip(), original_config=str(original_path),
                                original_config_sha256=sha256(original_path), startup_elf=str(boot_elf),
                                startup_elf_sha256=sha256(boot_elf), startup_guard=list(window),
                                startup_limitations={
                                    "counters_and_timer": "Auxiliary instructions advance Sail counters and CLINT time; no DUT-cycle equivalence is asserted.",
                                    "irq": "Checked prefix sets mtimecmp to all ones and requires mip=0; live time and external IRQ windows are not synchronized.",
                                    "uart": "Sail PMAs are page-granular and have no KV32 UART device (direction, width, ready, and serial timing).",
                                    "reservation": "Word-granule same-hart Store invalidation is configured; Sail has no option for KV32 trap/MRET invalidation.",
                                    "pma": "Only startup page execute permission differs; guest overlap fails and triggers original-only replay.",
                                    "htif": "Auxiliary ELF is the primary ELF (no HTIF symbol); terminate on the traced store, not HTIF.",
                                })
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(lambda c: run_case(sail, config_path, c, run_dir, args.timeout, cfg,
                                                       deviations.get(c["name"]), startup=startup), cases))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    count = Counter(r["status"] for r in results)
    counts = {key: count[key] for key in ("pass", "partial", "skip", "xfail", "fail", "blocked")}
    incomplete = sum("first_incomparable" in r for r in results)
    exit_status = int(bool(count["fail"] or count["blocked"] or incomplete or not (count["pass"] or count["xfail"])))
    out = {"schema_version": 2, "suite": "kv32-sail-diff", "exit_status": exit_status,
           "source_results": str(args.results.resolve()), "source_results_sha256": sha256(args.results),
           "analysis_tool": tool_identity(__file__, ROOT / "tests/kv32_provenance.py", ROOT / "tests/run_tests.py", DEVIATIONS_PATH),
           "analysis_argv": [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
           "sail": str(sail), "sail_version": version.stdout.strip(), "sail_sha256": sail_hash,
           "sail_config": str(config_path), "sail_config_sha256": sha256(config_path),
           "sail_model_inputs": model_inputs,
           "exclusions": EXCLUSIONS, "total": len(results), "counts": counts,
           "incomplete_control_flow_cases": incomplete, "unselected": unselected, "events_compared": sum(r.get("events_compared", 0) for r in results),
           "retirements_compared": sum(r.get("retirements_compared", 0) for r in results), "cases": results}
    path = run_dir / "results.json"
    path.write_text(json.dumps(out, indent=2) + "\n")
    for r in [r for r in results if r["status"] in ("fail", "blocked")][:20]:
        print(f"{r['status'].upper()} {r['name']}: " + str(r.get("error") or r.get("deviation_review") or r.get("mismatches", [None])[0]))
    print(json.dumps({"results": str(path), "total": len(results), **counts,
                      "events_compared": out["events_compared"], "retirements_compared": out["retirements_compared"]}))
    return exit_status


if __name__ == "__main__":
    sys.exit(main())
