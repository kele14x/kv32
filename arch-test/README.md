# KV32 ACT4 architectural tests

Runs the official RISC-V Architectural Certification Tests (ACT4) against the
KV32 Verilator simulator. Expected results come from the Sail reference model,
so this is evidence independent of the in-repository Python oracle.

## Pinned external dependencies

The test suites are Git submodules under `deps/`; generated output and native
Sail releases remain git-ignored. Initialize a fresh checkout with
`git submodule update --init --recursive` (or `make deps-init`).

Default location `deps/` at the repository root (override with `DEPS_DIR`):

| Item | Version / revision | Location |
|---|---|---|
| riscv-arch-test | `59bd6c22195d387e6036d31d61b3d0d1d6d8803e` (act4 branch) | `deps/riscv-arch-test` |
| Sail RISC-V model | 0.16, macOS arm64 release (sha256 `4684b20d263785ce9cbb4956d526c559582958ea3f14fb73e76a8ac2d6f82eaf`) | `deps/sail-0.16/bin/sail_riscv_sim` |
| GNU cross-GCC + binutils | riscv-collab upstream release 2026.12.25 (ACT4 requires GCC 15+) | `riscv32-unknown-elf-gcc` and `riscv32-unknown-elf-objdump` on PATH |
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
- `test_config.yaml` — ACT framework entry point (GNU cross-GCC/binutils + Sail on PATH).
- `known-deviations.json` — reviewed, spec-permitted deviations (see below).

Testbench words (sim-only; no RTL change): `kv32_sim --tohost 0x80FFFF00
--irq-ctrl 0x80FFFF04`. A successful store's bit 0 at the irq-ctrl word drives
`irq_meip` from the next cycle; reset clears it.

## Docker toolchains

```sh
make docker-toolchains       # initialize submodules and build kv32-toolchains:local
make docker-test             # full in-repository regression with GNU-built firmware
make docker-firmware        # compile and audit bare-metal firmware
make docker-test-elfs        # compile riscv-tests and all applicable ACT4 tests
make docker-riscv-tests      # compile and run the upstream RV32I/A machine tests
make docker-arch-test        # compile and run ACT4 on the Verilator simulator
```

The image is Linux amd64; the Make targets select `--platform linux/amd64` for
both building and running. ARM64 hosts need Docker's amd64 emulation (for example,
OrbStack). It uses the unpinned `ubuntu:24.04` tag and live Ubuntu APT repositories,
bare-metal GNU GCC/binutils, native G++, Verilator, checksum-verified Sail 0.16,
and the pinned ACT4 Python/Ruby dependencies.

The cross toolchain is the upstream `riscv-collab/riscv-gnu-toolchain` release
2026.12.25, archive `riscv32-elf-ubuntu-24.04-gcc.tar.xz`, verified against SHA-256
`1b02f7369ff979be1767b0a6a91aaef7e914384981acac123ca603e2d403d081`.
The verified release reports cross-GCC 16.1.0 and binutils 2.47.20260726;
the image checks GCC 15 or newer, as required by ACT4. Both riscv-tests and ACT4
use `riscv32-unknown-elf-gcc` and GNU binutils; the simulator uses native G++.
No native cross compiler, Ruby, uv, or Sail installation is required for these targets.

Outputs persist in the git-ignored `build/docker/` directory by default.
Override with `DOCKER_BUILD_DIR="$PWD/build/custom-docker"`; the container sees
it as `/work/kv32/build/docker`.
ISA ELFs and their manifest are under `riscv-tests/`; ACT4 ELFs are under
`act/act-work/kv32-rv32ia/elfs/`. Containers run as the invoking user's UID/GID.
`EXTENSIONS=I` narrows ACT4 builds; `RISCV_TESTS_ARGS="--filter rv32ua"` narrows
ISA execution. `TOOLCHAIN_IMAGE` selects a different image tag and
`DOCKER_BUILD_ARGS` passes optional image build flags. Build the image again
after changing the pinned ACT4 submodule.

The image contains ACT4's virtual environment so a macOS `.venv` in the mounted
submodule is never used. ACT4 generation can write generated tests in its
submodule; configuration and results stay in `build/docker/`.
UDB's binary dependencies are installed in the image under `/opt/udb-cache`,
so runtime containers do not need to download them.

On this workstation's current network, GitHub's release host resolves to an
unreachable address. The verified build used a container-only DNS override:

```sh
make docker-toolchains DOCKER_BUILD_ARGS='--add-host=release-assets.githubusercontent.com:185.199.108.133'
```

This does not change host DNS settings or disable TLS verification. Omit the
override on networks with working DNS; verify the address before reusing it.

GNU compiles all 64 selected ISA tests (plus five documented skips). Its
`rv32mi-p-ma_fetch` ELF has `EF_RISCV_RVC` because the upstream test embeds
compressed instructions for misaligned-fetch testing. KV32's strict ELF loader
rejects that flag, so `docker-riscv-tests` currently reports this test as a
runtime failure. The ELF build succeeds; no upstream source or ELF flags are
modified to bypass the loader's validation.

The upstream GNU image builds all 97 ACT4 ELFs, but ACT4 execution is currently
blocked: `tests/env/rvtest_trap_handler.h` unconditionally enables `.option rvc`
for alignment, which causes GNU to set `EF_RISCV_RVC` on every ELF. KV32 does not
implement C and its strict loader rejects these files. The upstream sources,
ELF flags, and loader validation are left unchanged. The earlier 96-pass ACT4
result below was obtained with Clang, not this GNU image.

## Running natively

```
make arch-test-elfs   # generate self-checking ELFs (Sail computes expected results)
make arch-test        # build the ACT-configuration simulator and run all ELFs
```

Install a host-native GCC 15+ toolchain providing `riscv32-unknown-elf-gcc` and
`riscv32-unknown-elf-objdump` on PATH, along with Sail and the ACT4 Python/Ruby
dependencies. The upstream prebuilt archive above is Linux amd64, not macOS ARM64.
Firmware and riscv-tests use GNU GCC/binutils as well. Use `make docker-firmware`
and `make docker-test` to avoid installing a cross compiler on the host.
The unmodified upstream riscv-tests flow uses GNU tools.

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

## Upstream riscv-tests (`make riscv-tests`)

This separate smoke/regression suite supplements ACT4 and Sail differential
checks; it is not architectural certification. The pinned riscv-tests revision
is `61d7d4863db26c864aeeb84c8381b614b762085e`, with riscv-test-env submodule
`6de71edb142be36319e380ce782c3d1830c65d68`.

```sh
make riscv-tests-fetch                     # initialize the pinned submodule and env
make riscv-tests
make riscv-tests RISCV_TESTS_ARGS="--seed 7 --req-stall 3 --rsp-stall 5"
```

`RISCV_TESTS_DIR` defaults to `deps/riscv-tests`. Only GNU GCC/binutils are
supported; `CROSS_COMPILE` defaults to `riscv32-unknown-elf-`.
Use `make docker-riscv-tests` to compile and execute in the toolchain image
without installing a host cross compiler.
`BUILD_DIR` defaults to `build/native-<configuration-hash>/` and must stay
under the repository's git-ignored `build/` directory. ACT4 uses its `act/`
subdirectory. To isolate toolchains, use e.g. `BUILD_DIR="$PWD/build/gcc"`.
`make riscv-tests-elfs` only compiles; `RISCV_TESTS_ARGS="--filter rv32ua"`
limits execution to matching test names.

The runner builds physical (`-p-`) RV32I, RV32A and applicable machine tests
with the unmodified upstream `env/p` and linker script, using RV32IA+Zicsr,
ILP32 and no linker relaxation (`gp` holds the upstream test number).
It obtains each ELF's `tohost` address from GNU nm. Pass requires simulator
exit 0, a passing summary, and a retired `tohost=1` store; no UART output is
required. Other nonzero values, simulator errors, assertions and timeouts fail.

The build manifest and per-run JSON retain dependency/tool versions, commands,
pass/fail counts and explicit skip reasons. The five excluded tests require
Zifencei, successful misaligned data accesses, debug triggers, user counter
aliases or PMP. Other ISA/virtual-memory groups are not selected. All programs
execute in KV32's machine-only mode; upstream feature checks skip U/S-dependent
branches. `scall` uses the environment's ECALL interception and does not execute
its local handler's `mepc` checks.

Verified on 2026-12-11: **64 pass, 5 documented skips, 0 failures**, both
without stalls and with seed 7 / request stalls 3 / response stalls 5.
The existing `make test` regression also passed all 1,885 cases.

Runner unit tests: `python3 -m unittest discover -s tests -p 'test_riscv_tests.py'`.
