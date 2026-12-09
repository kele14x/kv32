# KV32 ACT4 architectural tests

Runs the official RISC-V Architectural Certification Tests (ACT4) against the
KV32 Verilator simulator. Expected results come from the Sail reference model,
so this is evidence independent of the in-repository Python oracle.

## Pinned external dependencies (outside the source tree)

Default location `../kv32-deps` (override with `DEPS_DIR`):

| Item | Version / revision | Location |
|---|---|---|
| riscv-arch-test | `59bd6c22195d387e6036d31d61b3d0d1d6d8803e` (act4 branch) | `kv32-deps/riscv-arch-test` |
| Sail RISC-V model | 0.16, macOS arm64 release (sha256 `4684b20d263785ce9cbb4956d526c559582958ea3f14fb73e76a8ac2d6f82eaf`) | `kv32-deps/sail-0.16/bin/sail_riscv_sim` |
| LLVM/Clang + lld | Homebrew 23.1.7 | `/opt/homebrew/opt/llvm`, `/opt/homebrew/bin/ld.lld` |
| Ruby / uv / Bundler | per arch-test `.mise.toml` (Ruby 3.4.13, uv 0.13.10, Bundler 4.1.1), managed by mise | `~/.local/share/mise` |

Environment notes (macOS):
- mise must query api.github.com instead of mise-versions.jdx.dev
  (`mise settings set use_versions_host false`).
- The UDB gem ships a Linux-only `libz3.so` on macOS. A macOS arm64 Z3 4.15.4
  `libz3.dylib` (official Z3Prover release) must be installed as
  `~/.cache/udb/z3/z3-5.1.0/arm64/libz3.so.4.8` for the Ruby z3 gem to load.

## Files

- `kv32-rv32ia.yaml` — UDB description of the DUT (extensions and parameters,
  each tied to a KV32-M1-Design-Spec.md section).
- `sail.json` — Sail configuration matching the same implementation choices.
- `rvmodel_macros.h` — termination (tohost word), UART console, CLINT addresses,
  and MEIP set/clear through a testbench control word.
- `link.ld` — 16 MiB RAM at 0x8000_0000; the top 256 bytes are reserved for the
  testbench words below.
- `platform.json` — KV32 simulator configuration for the ACT build (16 MiB RAM,
  UART_DIV=2 so console output does not dominate simulation time).
- `test_config.yaml` — ACT framework entry point (clang + lld + Sail on PATH).
- `known-deviations.json` — reviewed, spec-permitted deviations (see below).

Testbench words (sim-only; no RTL change): `kv32_sim --tohost 0x80FFFF00
--irq-ctrl 0x80FFFF04`. A successful store's bit 0 at the irq-ctrl word drives
`irq_meip` from the next cycle; reset clears it.

## Running

```
make arch-test-elfs   # generate self-checking ELFs (Sail computes expected results)
make arch-test        # build the ACT-configuration simulator and run all ELFs
```

Optional: `EXTENSIONS=I`, `DEPS_DIR=...`, `BUILD_DIR=...`.
A test passes only when the tohost store reports pass AND the pin-decoded UART
console contains the ACT `TEST PASSED` line.

## Sail differential test (`make sail-diff`)

`tests/run_sail_diff.py` replays the regression fixtures of the latest
`make test` in the same BUILD_DIR on Sail 0.16 and compares architectural
events (pc/insn, GPR write-back, RAM effects, trap cause/tval) — events, not
cycles (spec 10.2). The Sail config is derived from `kv32-rv32ia/sail.json`
with the regression RAM size; deny regions model the KV32 PMA so unmapped
accesses fault identically. A small mtvec-init stub is prepended to each ELF
because Sail resets mtvec to 0 (KV32: MTVEC_RESET, spec 7.1).

Every excluded field and skipped case class is listed in the script's
EXCLUSIONS and in each results.json: counters/mtime/mip (tick-model
differences), mstatus reset value, UART (no Sail model), MTIE-enabled and
mstatus/mip-branching programs, runtime resets/faults/IRQ windows.
`tests/sail_diff_deviations.json` records reviewed spec-permitted divergences
(mcause WLRL canonicalization; LR/SC reservation clearing on trap/MRET,
spec 9.2). A listed case must fail only with its stated signature; any other
failure — or a listed case passing — fails the run.

Result (2026-12-09, regression run of 1883 cases): 1813 comparable cases,
**1154 pass, 639 documented skips, 20 known deviations, 0 unexpected
failures; 117,746 events compared.**

## Results (2026-12-08)

97 selected tests: I 39, Sm 27, InterruptsSm 8, Exceptions 6, Zaamo 9,
Zalrsc 2, Zicsr 6.

**96 pass, 1 known deviation, 0 unexpected failures.**

Known deviation: `Sm_mcause-00.elf` — `mcause` is a WLRL field. KV32 spec 7.1
canonicalizes software writes of illegal codes (exception→0, interrupt→3);
Sail 0.16 preserves every written value and ACT4 has no knob for this choice.
Both behaviors are legal; verified with a minimal program on both models.
The full failure output is retained in each results.json. Any other failure —
or this test starting to pass — fails the run.
