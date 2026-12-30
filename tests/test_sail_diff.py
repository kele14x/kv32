"""Permanent Sail oracle regressions: python3 -B tests/test_sail_diff.py."""
from copy import deepcopy
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

import kv32_provenance as provenance
import run_sail_diff as sail
from run_tests import branch, csr_instruction

CFG = {"ram_base": 0x80000000, "reset_pc": 0x80000000, "ram_bytes": 0x20000,
       "mtvec_reset": 0, "test_tohost": 0x80001000, "clock_hz": 10000000,
       "uart_div": 87, "mtime_addr": 0x0200BFF8, "mtimecmp_addr": 0x02004000}
TEXT = 0x80000200
DATA = 0x80001800
TOHOST = CFG["test_tohost"]
LBU = 0x0002C303  # lbu x6,0(x5)
NOP = 0x00000013


def pair(pc, insn, *, rd=0, data=0, addr=0, mem=None, width=1, csr=None, after=None):
    kv = {"event_" + field: 0 for field in (
        "kind", "rs1_addr", "rs2_addr", "rs1_data", "rs2_data", "rd_write", "rd_addr", "rd_data",
        "mem_valid", "mem_kind", "mem_addr", "mem_rmask", "mem_wmask", "mem_rdata", "mem_wdata",
        "csr_valid", "csr_addr", "csr_read", "csr_write", "csr_rdata", "csr_wdata", "trap_cause",
        "trap_tval", "mepc", "mcause", "mtval")}
    kv.update(event_valid=1, event_insn_valid=1, event_insn=insn, event_pc_before=pc,
              event_pc_after=pc + 4 if after is None else after, event_mstatus=0x1800,
              event_rd_write=int(bool(rd)), event_rd_addr=rd, event_rd_data=data if rd else 0)
    sv = {"pc": pc, "insn": insn, "priv": "M", "trap": None, "pending": None, "transition": None,
          "gpr": {rd: data} if rd else {}, "csr_rd": {}, "csr_wr": {}, "mem": []}
    if mem:
        reading = mem == "R"
        lane = addr & 3
        kv.update(event_mem_valid=1, event_mem_addr=addr, event_mem_kind=1 if reading else 2)
        direction = 'r' if reading else 'w'
        kv[f"event_mem_{direction}mask"] = ((1 << width) - 1) << lane
        kv[f"event_mem_{direction}data"] = data << (lane * 8)
        sv["mem"] = [(mem if reading else "W-write", addr, width, data)]
    if csr:
        address, read, write, old, new = csr
        kv.update(event_csr_valid=1, event_csr_addr=address, event_csr_read=int(read), event_csr_write=int(write),
                  event_csr_rdata=old, event_csr_wdata=new)
        if read and not write:
            sv["csr_rd"][address] = old
        if write:
            sv["csr_wr"][address] = new
    return kv, sv


def finish(pc):
    return [pair(pc, 0x80001F37, rd=30, data=TOHOST), pair(pc + 4, 0x00100F93, rd=31, data=1),
            pair(pc + 8, 0x01FF2023, addr=TOHOST, data=1, mem="W", width=4)]


def control(*, addr=DATA, insn=LBU, rd=6, data=128):
    return list(zip(pair(TEXT, insn, rd=rd, data=data, addr=addr, mem="R"), *finish(TEXT + 4)))


def step_log(events):
    blocks = []
    for i, event in enumerate(events):
        pc, insn = event["pc"], event["insn"]
        block = [f"mem[X,0x{pc:09X}] -> 0x{insn & 0xFFFF:04X}",
                 f"mem[X,0x{pc + 2:09X}] -> 0x{insn >> 16:04X}",
                 f"[{i}] [{event['priv']}]: 0x{pc:08X} (0x{insn:08X}) insn"]
        for kind, addr, width, data in event["mem"]:
            mode = '<-' if kind.endswith('-write') else '->'
            block.append(f"mem[{kind.split('-')[0]},0x{addr:09X}] {mode} 0x{data:0{width * 2}X}")
        block.extend(f"CSR csr (0x{addr:03X}) -> 0x{value:08X}" for addr, value in event["csr_rd"].items())
        block.extend(f"x{rd} <- 0x{data:08X}" for rd, data in event["gpr"].items())
        block.extend(f"CSR csr (0x{addr:03X}) <- 0x{value:08X}" for addr, value in event["csr_wr"].items())
        blocks.append("\n".join(block))
    return "\n\n".join(blocks) + "\n\n"


class CompareTests(unittest.TestCase):
    def compare(self, kv, sv, status, field=None):
        r = sail.classify(sail.compare_case(kv, sv, CFG), None)
        self.assertEqual(status, r["status"], r)
        if field:
            self.assertIn(field, [m["field"] for m in r["mismatches"]], r)
        return r

    def test_parser_interrupt_and_lower_privilege_fetch_trap(self):
        csrs = ("CSR mstatus (0x300) <- 0x00001880\nCSR mepc (0x341) <- 0x80000200\n\n")
        interrupt = ("handling int#machine-timer-interrupt at priv M | tval=0x0 | tval2=0x0 | tinst=0x0\n" + csrs)
        exception = ("trapping from U to M to handle fetch-access-fault\n"
                     "handling exc#fetch-access-fault at priv M | tval=0x80000200 | tval2=0x0 | tinst=0x0\n" + csrs)
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "sail.log"
            trace.write_text(interrupt + exception)
            irq, fetch = sail.parse_sail(trace)
            self.assertEqual(irq["trap"]["cause"], 0x80000007)
            self.assertEqual((fetch["priv"], fetch["trap"]["target_priv"], fetch["trap"]["cause"]), ("U", "M", 1))
            trace.write_text(exception.replace("U to M", "U to S"))
            with self.assertRaisesRegex(ValueError, "malformed/duplicate record"):
                sail.parse_sail(trace)

    def test_original_lbu_counterexamples(self):
        dut, sv = control()
        self.compare(dut, sv, "pass")
        for fields, error in (({"event_rd_data": 0x81}, "rd.data.x6"),
                              ({"event_mem_addr": DATA + 4}, "mem.read.address"),
                              ({"event_mem_addr": CFG["mtime_addr"]}, "mem.read.address"),
                              ({"event_mem_rdata": 0x81, "event_rd_data": 0x81}, "mem.read.data[0]"),
                              ({"event_mem_rmask": 3}, "mem.read.mask"),
                              ({"event_mem_kind": 2}, "mem.kind"),
                              ({"event_mem_valid": 0}, "mem.valid"),
                              ({"event_rd_addr": 7}, "rd.address"),
                              ({"event_rd_write": 0}, "rd.presence")):
            with self.subTest(fields=fields):
                kv = deepcopy(dut)
                kv[0].update(fields)
                self.compare(kv, sv, "fail", error)
        wrong_width = deepcopy(sv)
        wrong_width[0]["mem"][0] = ("R", DATA, 2, 0x80)
        self.compare(dut, wrong_width, "fail", "mem.read.width")
        wrong_direction = deepcopy(sv)
        wrong_direction[0]["mem"][0] = ("W-write", DATA, 1, 0x80)
        self.compare(dut, wrong_direction, "fail", "mem.read.presence")

    def test_zero_write_nonzero_lane_and_x0_load(self):
        kv, sv = control(addr=DATA + 2, data=0)
        self.compare(kv, sv, "pass")
        kv[0]["event_rd_write"] = 0
        self.compare(kv, sv, "fail", "rd.presence")
        kv, sv = control(addr=DATA + 2, data=0x80)
        self.compare(kv, sv, "pass")
        kv[0]["event_mem_rdata"] |= 0xA5
        self.compare(kv, sv, "fail", "mem.read.unused_lanes")
        kv, sv = control(insn=LBU & ~(31 << 7), rd=0)
        self.compare(kv, sv, "pass")
        kv[0]["event_mem_rdata"] = 0x81
        self.compare(kv, sv, "fail", "mem.read.data[0]")

    def test_csr_intent_address_and_effect(self):
        csr = csr_instruction("CSRRWI", 2, 0x340, 7)
        kv, sv = zip(pair(TEXT, csr, rd=2, csr=(0x340, True, True, 0, 7)), *finish(TEXT + 4))
        self.compare(kv, sv, "pass")
        for key, value, field in (("write", 0, "csr.write_intent"), ("read", 0, "csr.read_intent"),
                                  ("addr", 0x341, "csr.addr"), ("wdata", 5, "csr.wdata.kv32_contract")):
            with self.subTest(key=key):
                wrong = deepcopy(kv)
                wrong[0]["event_csr_" + key] = value
                self.compare(wrong, sv, "fail", field)
        wrong = deepcopy(sv)
        wrong[0]["csr_wr"] = {}
        self.compare(kv, wrong, "fail", "csr.sail_write_addresses")

    def test_nondeterminism_ram_replay_and_clear(self):
        first = pair(TEXT, csr_instruction("CSRRS", 7, 0x344), rd=7, data=8, csr=(0x344, True, False, 8, 0))
        first[1]["gpr"][7] = first[1]["csr_rd"][0x344] = 0
        store = pair(TEXT + 4, 0x00728123, addr=DATA + 2, data=8, mem="W")  # sb x7,2(x5)
        store[1]["mem"][0] = ("W-write", DATA + 2, 1, 0)
        load = pair(TEXT + 8, LBU, rd=6, addr=DATA + 2, data=8, mem="R")
        load[1]["gpr"][6] = 0
        load[1]["mem"][0] = ("R", DATA + 2, 1, 0)
        overwrite = pair(TEXT + 12, 0x00028123, addr=DATA + 2, mem="W")  # sb x0,2(x5)
        deterministic = pair(TEXT + 16, LBU, rd=6, addr=DATA + 2, mem="R")
        kv, sv = zip(first, store, load, overwrite, deterministic, *finish(TEXT + 20))
        r = self.compare(kv, sv, "partial")
        self.assertTrue(r["termination_matched"])
        self.assertTrue(any(x["field"] == "mem.read.data[0]" and x["sources"] == ["mip"] for x in r["exclusions"]))
        changed = deepcopy(kv)
        changed[2].update(event_mem_rdata=9 << 16, event_rd_data=9)
        self.compare(changed, sv, "fail", "mem.read.data[0].replay")
        changed = deepcopy(kv)
        changed[4].update(event_mem_rdata=1 << 16, event_rd_data=1)
        self.compare(changed, sv, "fail", "mem.read.data[0]")
        changed = deepcopy(kv)
        changed[3]["event_pc_before"] += 4
        self.compare(changed, sv, "fail", "pc")
        # Replacing x7 itself must clear its provenance even if x6 is still tainted.
        clear = pair(TEXT + 20, 0x00000393, rd=7)
        use = pair(TEXT + 24, 0x00138393, rd=7, data=1)
        kv, sv = zip(first, store, load, overwrite, deterministic, clear, use, *finish(TEXT + 28))
        self.compare(kv, sv, "partial")
        kv[6]["event_rd_data"] = 2
        self.compare(kv, sv, "fail", "rd.data.x7")

    def test_control_boundary_is_verified_never_resynchronized(self):
        read = pair(TEXT, csr_instruction("CSRRS", 7, 0x344), rd=7, data=8, csr=(0x344, True, False, 8, 0))
        read[1]["gpr"][7] = read[1]["csr_rd"][0x344] = 0
        conditional = pair(TEXT + 4, branch(7, 0, 8, not_equal=True), after=TEXT + 12)
        k, s = zip(read, conditional, *finish(TEXT + 12))
        s[2]["pc"] = TEXT + 8
        result = self.compare(k, s, "partial")
        self.assertEqual(result["first_incomparable"]["field"], "pc_after")
        self.assertFalse(result["termination_matched"])
        changed = deepcopy(k)
        changed[1]["event_mstatus"] ^= 8
        self.compare(changed, s, "fail", "snapshot.mstatus.kv32_contract")
        changed = deepcopy(k)
        changed[1]["event_pc_after"] += 2
        self.compare(changed, s, "fail", "pc_after")

    def test_completeness_and_sail_long_tail(self):
        kv, sv = control()
        self.compare(kv, (*sv, pair(TEXT + 0x10, NOP)[1]), "pass")
        self.compare([], sv, "fail", "trace.empty")
        self.compare(kv[:1], sv, "fail", "termination.missing")
        self.compare(kv, sv[:-1], "fail", "trace.sail_exhausted")
        bad = deepcopy(sv)
        bad[-1]["mem"][0] = ("W-write", TOHOST, 4, 2)
        self.compare(kv, bad, "fail", "termination.sail_value")

    def test_only_exact_complete_structured_waiver(self):
        kv, sv = control()
        # Use a register whose differing value is not consumed later.
        k0, s0 = pair(TEXT - 4, 0x00400393, rd=7, data=4)
        s0["gpr"][7] = 5
        k, s = (k0, *kv), (s0, *sv)
        entry = {"name": "fixture", "elf_sha256": "a" * 64, "class": "unit",
                 "reason": "isolated regression signature", "spec": "fixture", "derived": [],
                 "signature": sail.mismatch(0, TEXT - 4, "rd.data.x7", 5, 4)}
        actual = sail.compare_case(k, s, CFG)
        actual.update(name="fixture", elf_sha256="a" * 64)
        self.assertEqual("xfail", sail.classify(deepcopy(actual), entry)["status"])
        for variant in ("split", "extra", "other_elf", "other_name", "xpass", "missing_terminal"):
            with self.subTest(variant=variant):
                bad = deepcopy(actual)
                if variant == "split":
                    bad["mismatches"] = [dict(entry["signature"], expected=6), dict(entry["signature"], event=1, actual=6)]
                elif variant == "extra":
                    wrong = deepcopy(k)
                    wrong[1]["event_mem_rmask"] = 3
                    bad.update(sail.compare_case(wrong, s, CFG))
                    self.assertEqual(entry["signature"], bad["mismatches"][0])
                    self.assertIn("mem.read.mask", [m["field"] for m in bad["mismatches"]])
                elif variant == "other_elf":
                    bad["elf_sha256"] = "b" * 64
                elif variant == "other_name":
                    bad["name"] = "different"
                elif variant == "xpass":
                    bad["mismatches"] = []
                else:
                    bad["termination_matched"] = False
                self.assertEqual("fail", sail.classify(bad, entry)["status"])


class RunnerCLITests(unittest.TestCase):
    def setUp(self):
        root_build = Path(os.environ.get("KV32_UNIT_BUILD_DIR", sail.ROOT / "build"))
        root_build.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="sail-oracle-test-", dir=root_build)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / "native"
        self.folder.mkdir()
        (self.folder / "obj").mkdir()
        generated = self.folder / "generated"
        generated.mkdir()
        self.sim = self.folder / "obj" / "kv32_sim"
        self.sim.write_text("#!/bin/sh\nexit 99\n")
        self.sim.chmod(0o700)
        for name in provenance.GENERATED:
            (generated / name).write_text(json.dumps(CFG))
        inputs = {"head": provenance.checkout_revision(sail.ROOT), "sources": {"project.json": sail.sha256(sail.ROOT / "project.json")},
                  "config_source": str(generated / "platform.json"), "config_sha256": sail.sha256(generated / "platform.json"),
                  "generated": {n: sail.sha256(generated / n) for n in provenance.GENERATED}, "config": CFG}
        build = {"schema_version": 1, "pipeline_version": 2, "build_id": provenance.digest_json(inputs),
                 "inputs": inputs, "sim_sha256": sail.sha256(self.sim)}
        provenance.write_json(provenance.build_sidecar(self.sim), build)
        self.build = provenance.load_build(self.sim, 2, build_dir=self.folder)
        self.fake_sail = self.root / "sail"
        self.fake_sail.write_text(f"#!{sys.executable}\n"
                                  "import sys\nfrom pathlib import Path\n"
                                  "if sys.argv[1:] == ['--version']: print('0.16'); sys.exit(0)\n"
                                  "elf = Path(sys.argv[3]); out = Path(sys.argv[sys.argv.index('--trace-output') + 1]);\n"
                                  "out.write_text(elf.with_suffix('.sail-fixture').read_text())\n"
                                  "sys.exit(7 if elf.parent.name == 'bad_process' else 0)\n")
        self.fake_sail.chmod(0o700)
        self.results_dir = self.folder / "source-run"
        self.results_dir.mkdir()
        self.cases = []

    def fixture(self, name):
        start = pair(CFG["reset_pc"], sail.encode_jal(TEXT, CFG["reset_pc"]), after=TEXT)
        kv_body, sv_body = control()
        kv, sv = [start[0], *kv_body], [start[1], *sv_body]
        if name == "good":
            sv.append(pair(TEXT + 16, NOP)[1])
        elif name == "bad_address":
            kv[1]["event_mem_addr"] += 4
        elif name == "sail_no_terminal":
            sv.pop()
        elif name == "sail_non_m":
            sv[1]["priv"] = "U"
        recorded_retires = len(kv) + int(name == "bad_count")
        if name == "dut_empty":
            kv = []
        elif name == "dut_first_only":
            kv = kv[:1]
        elif name == "dut_no_store":
            kv.pop()
            recorded_retires -= 1
        elif name == "bad_order":
            kv[1]["event_order"] = 7
        directory = self.results_dir / name
        directory.mkdir()
        elf = directory / "program.elf"
        elf.write_bytes(b"fixture ELF identity: " + name.encode())
        log = step_log(sv)
        if name == "sail_malformed":
            log = log.replace("x6 <- 0x00000080", "x6 <-- corrupted")
        elif name == "sail_empty":
            log = ""
        elif name == "sail_truncated":
            log = log[:-2]
        elif name == "sail_bad_index":
            log = log.replace("[1] [M]", "[7] [M]")
        elf.with_suffix(".sail-fixture").write_text(log)
        trace, summary_path = directory / "trace.jsonl", directory / "summary.json"
        command = [str(self.sim), "--elf", str(elf), "--summary", str(summary_path), "--trace", str(trace)]
        invocation = provenance.Invocation(command, self.build)
        summary = dict(invocation.params, pipeline_version=2, schema_version=1, run_id=invocation.run_id,
                       build_id=self.build.manifest["build_id"], exit_status=0, clock_hz=CFG["clock_hz"],
                       uart_div=CFG["uart_div"], resets=0, outcome="pass", tohost_value=1,
                       retirements=recorded_retires, exceptions=0, interrupts=0, cycles=40)
        summary_path.write_text(json.dumps(summary))
        lines = []
        for i, k in enumerate(kv):
            k.update(epoch=0, epoch_start_cycle=2, cycle=4 + i, event_order=k.get("event_order", i))
            lines.append(json.dumps(k))
        trace.write_text("".join(line + "\n" for line in lines))
        invocation.validate(0)
        self.cases.append({"name": name, "directory": str(directory), "status": "pass", "summary": summary,
                           "returncode": 0, "command": command, "invocation": invocation.evidence()})

    def cli(self):
        path = self.results_dir / "results.json"
        provenance.write_json(path, {"provenance_schema": 1, "pipeline_version": 2, "suite": "kv32-rv32ia",
                                     "sim": str(self.sim), "sim_sha256": self.build.sha256, "config": CFG,
                                     "build": self.build.evidence(), "cases": self.cases, "failed": 0,
                                     "exit_status": 0, "passed": len(self.cases), "run_directory": str(self.results_dir)})
        provenance.seal_regression_results(path)
        run = subprocess.run([sys.executable, "-B", sail.__file__, "--results", str(path), "--sail", str(self.fake_sail),
                              "--build-dir", str(self.folder), "--jobs", "2"], capture_output=True, text=True)
        self.assertIn(run.returncode, (0, 1), (run.stdout, run.stderr))
        report = Path(json.loads(run.stdout.splitlines()[-1])["results"])
        return run.returncode, json.loads(report.read_text())

    def test_real_cli_good_exit(self):
        self.fixture("good")
        code, report = self.cli()
        self.assertEqual(0, code, report)
        self.assertEqual(1, report["counts"]["pass"])
        self.assertTrue(report["cases"][0]["termination_matched"])

    def test_real_cli_negative_matrix(self):
        expected = {"bad_address": "mem.read.address", "sail_no_terminal": "trace.sail_exhausted",
                    "sail_non_m": "privilege", "bad_count": "summary/trace event counts disagree",
                    "dut_empty": "DUT trace empty", "dut_first_only": "summary/trace event counts disagree",
                    "dut_no_store": "unique matching tohost", "bad_order": "invalid validity/order/epoch",
                    "sail_malformed": "malformed/duplicate record", "sail_empty": "final step delimiter",
                    "sail_truncated": "final step delimiter", "sail_bad_index": "malformed/duplicate record",
                    "bad_process": "Sail process exit 7"}
        self.fixture("good")
        for name in expected:
            self.fixture(name)
        code, report = self.cli()
        self.assertEqual(1, code, report)
        self.assertEqual(len(expected), report["counts"]["fail"])
        self.assertEqual(1, report["counts"]["pass"])
        for case in report["cases"][1:]:
            with self.subTest(case=case["name"]):
                actual = case.get("error") or " ".join(m["field"] for m in case["mismatches"])
                self.assertIn(expected[case["name"]], actual, case)

    def test_checked_bootstrap(self):
        cfg = dict(CFG, mtvec_reset=0x80000100)
        source, output = self.root / "source.elf", self.root / "boot.elf"
        reset, entry = cfg["reset_pc"], TEXT
        jump = sail.encode_jal(entry, reset)
        header = struct.pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01", 2, 243, 1, reset, 52, 0, 0, 52, 32, 1, 0, 0, 0)
        segment = struct.pack("<8I", 1, 84, reset, reset, 4, 4, 5, 4)
        source.write_bytes(header + segment + struct.pack("<I", jump))
        boot = sail.prepend_mtvec_stub(source, output, cfg)
        [dut], _ = zip(pair(reset, jump, after=entry))
        dut_events = [dut, pair(entry, NOP)[0]]
        sv = [pair(pc, insn)[1] for pc, insn in boot[2]]
        sv[1]["gpr"] = {31: reset}
        sv[2]["gpr"] = {31: cfg["mtvec_reset"]}
        sv[3]["csr_wr"] = {0x305: cfg["mtvec_reset"]}
        sv[4]["gpr"] = {31: 0}
        sv.append(pair(entry, NOP)[1])
        sail.check_bootstrap(dut_events, sv, boot, cfg)
        sv[4]["gpr"][31] = 1
        with self.assertRaisesRegex(ValueError, "bootstrap step 4"):
            sail.check_bootstrap(dut_events, sv, boot, cfg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
