"""Gate G controls for the real Sail 0.16 startup and platform configuration."""
from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest

import run_sail_diff as sail
from run_tests import (Code, Config, atomic_instruction, atomic_reservation_fixture, atomic_trap_fixture,
                       csr_instruction, fixture, jal, jalr, lw, platform_interrupts, reference, store)


class SailModelTests(unittest.TestCase):
    def setUp(self):
        path = os.environ.get("KV32_GATE_SAIL") or shutil.which("sail_riscv_sim")
        self.binary = Path(path) if path else sail.ROOT / "deps/sail-0.16/bin/sail_riscv_sim"
        if not self.binary.is_file() and not path:
            self.binary = Path("/opt/sail/bin/sail_riscv_sim")
        if not self.binary.is_file() and not path:
            self.skipTest("native Sail 0.16 unavailable (set KV32_GATE_SAIL)")
        self.cfg = Config.load()
        self.cfg_map = asdict(self.cfg)
        build = Path(os.environ.get("KV32_UNIT_BUILD_DIR", sail.ROOT / "build"))
        build.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix="gate-g-sail-unit-", dir=build)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        base = json.loads(sail.DEFAULT_SAIL_CONFIG.read_text())
        override = json.loads((sail.ROOT / "config/sail-gate-override.json").read_text())
        original, guarded, self.window = sail.prepare_sail_config(base, override, self.cfg_map)
        self.guarded = self.root / "guarded.json"
        self.original = self.root / "original.json"
        self.guarded.write_text(json.dumps(guarded))
        self.original.write_text(json.dumps(original))
        self.boot_elf = self.root / "startup.elf"
        self.prefix = sail.write_sail_startup(self.boot_elf, self.cfg_map, self.window)
        self.initial = dict(self.cfg_map, sail_guest_initial={"mtimecmp": (1 << 64) - 1,
                            "mstatus": 0x1800, "mtvec": self.cfg.mtvec_reset, "mip": 0})

    def replay(self, image, name, *, boot=True, limit=100):
        guest = self.root / (name + ".elf")
        guest.write_bytes(image.elf)
        loaded = sail.guest_image(guest, self.cfg_map)
        elves = [self.boot_elf, guest] if boot else [guest]
        path = self.guarded if boot else self.original
        events = sail.replay_sail(self.binary, path, elves, self.root / name, limit, 10, {})
        self.assertEqual(image.elf, guest.read_bytes())
        self.assertEqual(loaded["sha256"], sail.sha256(guest))
        if boot:
            events, pending = sail.check_sail_startup(events, self.prefix, self.cfg_map)
            self.assertEqual(0, pending)
        return events

    def layout(self, target_offset):
        cfg = self.cfg
        target = cfg.text + target_offset
        code = Code(target)
        code.li(6, cfg.reset_pc)
        load_pc = code.emit(lw(7, 6))
        code.li(6, cfg.ram_base + cfg.ram_bytes - 16)
        code.emit(lw(8, 6))  # This was the last word of the old in-RAM bootstrap.
        code.emit(lw(9, 6, 12))  # Two file-backed and two implicit zero bytes.
        code.li(6, cfg.test_tohost + 0x900)
        code.emit(lw(10, 6))  # Explicit PT_LOAD BSS.
        code.emit(csr_instruction("CSRRS", 11, 0x340))  # Reset CSR, no prefix side effect.
        code.emit(csr_instruction("CSRRS", 12, 0x300))
        code.finish(cfg)
        args = (Code(cfg.text),) if target_offset else (code,)
        image = fixture(cfg, *args, extra_blocks=(code,) if target_offset else (), ram_end_halfword=0xcafe)
        elf = bytearray(image.elf)
        segment_offset = struct.unpack_from("<I", elf, 56)[0]
        original = jal(0, target - cfg.reset_pc)
        struct.pack_into("<I", elf, segment_offset, original)
        struct.pack_into("<I", image.ram, cfg.reset_pc - cfg.ram_base, original)
        image.elf = bytes(elf)
        return image, load_pc, original

    def test_original_reset_and_tail_bytes_are_not_replaced(self):
        c = self.cfg
        for offset in (0, 0x44):
            with self.subTest(target_offset=offset):
                image, load_pc, original = self.layout(offset)
                guest = self.replay(image, f"untouched-{offset}")
                standalone = self.replay(image, f"standalone-{offset}", boot=False)
                idx = next(i for i, event in enumerate(guest) if event["pc"] == load_pc)
                self.assertEqual(original, guest[0]["insn"])
                self.assertEqual(original, guest[idx]["gpr"][7])
                self.assertEqual(guest[idx]["mem"], standalone[idx]["mem"])
                seen = {reg: value for event in guest for reg, value in event["gpr"].items()}
                self.assertEqual({8: 0, 9: 0xcafe0000, 10: 0, 11: 0, 12: 0x1800}, {i: seen[i] for i in range(8, 13)})
                dut = reference(c, image).events
                good = sail.compare_case(dut, guest, self.initial)
                self.assertEqual([], good["mismatches"], good)
                self.assertTrue(good["termination_matched"], good)
                # Mutate both load data and destination coherently to the old patch word.
                patched = sail.encode_jal(c.ram_base + c.ram_bytes - 32, c.reset_pc)
                self.assertNotEqual(original, patched)
                bad = deepcopy(dut)
                bad[idx].update(event_rd_data=patched, event_mem_rdata=patched)
                result = sail.compare_case(bad, guest, self.initial)
                self.assertTrue(any(m["event"] == idx and m["field"].startswith("mem.read.data")
                                    for m in result["mismatches"]), result)

    def test_guard_rejects_fetch_data_atomic_and_partial_overlap(self):
        cfg = self.cfg
        for kind in ("fetch", "load", "atomic", "partial"):
            with self.subTest(kind=kind):
                code = Code(cfg.text)
                address = self.window[0] - 2 if kind == "partial" else self.window[1] - 4
                code.li(6, address)
                code.emit({"fetch": jalr(0, 6), "load": lw(7, 6), "atomic": atomic_instruction("LR.W", 7, 6),
                           "partial": lw(7, 6)}[kind])
                code.finish(cfg)
                image = fixture(cfg, code)
                expected = reference(cfg, image)
                adjusted = self.replay(image, kind, limit=60)
                hit = sail.startup_page_overlap(expected.events, adjusted, self.window, cfg.test_tohost)
                self.assertIsNotNone(hit)
                self.assertEqual(address, hit["address"])
                if kind == "partial":
                    self.assertEqual([self.window[0], self.window[0] + 2], hit["overlap"])
                # Also prove a malformed/truncated adapted result is not needed to detect the DUT overlap.
                self.assertEqual(hit, sail.startup_page_overlap(expected.events, [], self.window, cfg.test_tohost))

    def test_runner_keeps_overlap_failed_even_if_original_only_replay_passes(self):
        cfg = self.cfg
        program = Code(cfg.text)
        program.li(5, cfg.mtvec_reset)
        program.emit(csr_instruction("CSRRW", 0, 0x305, 5))
        program.li(6, self.window[1] - 4)
        program.emit(lw(7, 6))
        program.finish(cfg)
        image = fixture(cfg, program)
        dut = reference(cfg, image)
        case_dir = self.root / "case"
        case_dir.mkdir()
        (case_dir / "program.elf").write_bytes(image.elf)
        summary = dict(pipeline_version=2, exit_status=1, resets=0, reset_cycles=2, fault=None, irq_start=None,
                       outcome="fail", tohost_value=2, test_tohost=cfg.test_tohost, cycles=len(dut.events) + 3,
                       **{field: dut.counts[field] for field in ("retirements", "exceptions", "interrupts")})
        (case_dir / "summary.json").write_text(json.dumps(summary))
        (case_dir / "trace.jsonl").write_text("".join(json.dumps(dict(e, cycle=i+3, epoch_start_cycle=2, epoch=0)) + "\n"
                                                     for i, e in enumerate(dut.events)))
        case = dict(name="overlap", directory=str(case_dir), summary=summary, returncode=1)
        startup = (self.boot_elf, self.prefix, self.window, self.original)
        result = sail.run_case(self.binary, self.guarded, case, self.root, 10, self.cfg_map, startup=startup)
        self.assertEqual("fail", result["status"], result)
        self.assertIn("startup input not equivalent", result["error"])
        original = result["sail_original_replay"]
        self.assertEqual([], original["mismatches"], original)
        self.assertTrue(original["termination_matched"], original)
        self.assertEqual(result["elf_sha256"], original["sail_elf_sha256"])

    def test_clint_seed_and_machine_return(self):
        cfg = self.cfg
        code = Code(cfg.text)
        code.li(6, cfg.mtimecmp_addr)
        code.emit(lw(7, 6))
        code.emit(lw(8, 6, 4))
        code.emit(csr_instruction("CSRRS", 9, 0x344))
        code.emit(csr_instruction("CSRRS", 10, 0x301))
        code.emit(0x00000073)
        code.finish(cfg)
        handler = Code(cfg.mtvec_reset)
        handler.emit(csr_instruction("CSRRS", 11, 0x341))
        handler.emit(0x00458593)  # addi x11,x11,4
        handler.emit(csr_instruction("CSRRW", 0, 0x341, 11))
        handler.emit(0x30200073)
        events = self.replay(fixture(cfg, code, handler=handler), "machine")
        seen = {reg: value for event in events for reg, value in event["gpr"].items()}
        self.assertEqual({7: 0xffffffff, 8: 0xffffffff, 9: 0, 10: 0x40000105}, {i: seen[i] for i in range(7, 11)})
        trap = next(i for i, event in enumerate(events) if event["trap"])
        self.assertEqual(11, events[trap]["trap"]["cause"])
        self.assertEqual(cfg.mtvec_reset, events[trap + 1]["pc"])
        self.assertEqual([("M", "M")], [e["transition"] for e in events if e["transition"]])

    def test_controlled_irqs_match_next_unexecuted_instruction(self):
        images = {}

        class Capture:
            def case(self, name, image, **_):
                if name in ("platform_irq_timer_zero", "platform_irq_mret_retrap_zero"):
                    images[name] = image

        platform_interrupts(Capture(), self.cfg)
        self.assertEqual(2, len(images))
        for name, image in images.items():
            with self.subTest(name=name):
                events = self.replay(image, name)
                # Timer: both compare halves must have committed; the interrupt
                # is delivered before the following CSRRS. Software: the last
                # CSR enable takes effect before the next fetch, including retrap.
                if "retrap" in name:
                    expected = [(self.cfg.text + 0x3c, 0x80000003)] * 2
                else:
                    expected = [(self.cfg.text + 0x40, 0x80000007)]
                actual = [(e["pc"], e["trap"]["cause"]) for e in events if e["trap"] and e["trap"]["cause"] >> 31]
                self.assertEqual(expected, actual)
                if "retrap" in name:
                    self.assertEqual(actual[0], actual[1])
                    for i, e in enumerate(events[:-1]):
                        if e["transition"] and events[i + 1]["trap"]:
                            self.assertEqual(actual[1][1], events[i + 1]["trap"]["cause"])
                            break
                    else:
                        self.fail("missing immediate MRET retrap")

    def test_mcause_does_not_assume_sail_preserves_every_write(self):
        code = Code(self.cfg.text)
        for value in (11, 8, 0x40000003, 0x80000007, 0x80000042, 0x8000000b):
            code.li(6, value)
            code.emit(csr_instruction("CSRRW", 0, 0x342, 6))
            code.emit(csr_instruction("CSRRS", 7, 0x342))
        code.finish(self.cfg)
        image = fixture(self.cfg, code)
        ref = reference(self.cfg, image).events
        kv = [e["event_rd_data"] for e in ref if e["event_rd_addr"] == 7]
        model = [e["gpr"][7] for e in self.replay(image, "mcause") if 7 in e["gpr"]]
        self.assertEqual([11, 0, 0, 0x80000007, 0x80000003, 0x8000000b], kv)
        self.assertEqual([11, 8, 8, 0x80000007, 0x80000007, 0x8000000b], model)

    def test_word_granule_and_independent_reservation_limits(self):
        for name in ("overlap_byte_lane1", "overlap_byte_lane2", "overlap_byte", "overlap_half", "same_value",
                     "nonoverlap_store", "wrong_address"):
            with self.subTest(name=name):
                image = atomic_reservation_fixture(self.cfg, name)
                events = self.replay(image, name)
                dut = reference(self.cfg, image).events
                # The functional model's subword request payload still carries
                # inactive bits; compare SC effects rather than its bus payload.
                expected = [(e["event_pc_before"], e["event_rd_data"], bool(e["event_mem_wmask"]))
                            for e in dut if e["event_mem_kind"] == 4]
                observed = [(e["pc"], next(iter(e["gpr"].values())), bool(e["mem"])) for e in events
                            if e["insn"] is not None and e["insn"] & 0xf800707f == 0x1800202f]
                self.assertEqual(expected, observed)
                self.assertIn(("W-write", self.cfg.test_tohost, 4, 1), [m for e in events for m in e["mem"]])
        # The model retains reservations across trap/MRET when no explicit SC consumes them.
        image = atomic_trap_fixture(self.cfg, "mret_loss")
        result = sail.compare_case(reference(self.cfg, image).events, self.replay(image, "mret_lr_limit"), self.initial)
        fields = [m["field"] for m in result["mismatches"]]
        self.assertIn("mem.write.presence", fields)
        self.assertNotIn("mret.transition", fields)

    def test_uart_direction_and_width_are_not_claimed_equivalent(self):
        for name in ("tx_read", "tx_halfword", "status_write"):
            with self.subTest(name=name):
                code = Code(self.cfg.text)
                code.li(6, self.cfg.uart_status_addr if name == "status_write" else self.cfg.uart_tx_addr)
                code.emit({"tx_read": lw(7, 6), "tx_halfword": store("SH", 0, 6),
                           "status_write": store("SW", 0, 6)}[name])
                code.finish(self.cfg)
                image = fixture(self.cfg, code)
                actual = self.replay(image, name)
                expected = reference(self.cfg, image).events
                result = sail.compare_case(expected, actual, self.initial, tohost_value=2)
                self.assertIn("kind", [m["field"] for m in result["mismatches"]], result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
