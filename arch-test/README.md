# KV32 ACT4 architectural tests

ACT4 runs Sail-generated self-checking ELFs on the M2 Verilator simulator. It is distinct from direct Sail trace comparison. [Gate G](../docs/kv32-m2-gate-g-closure-task.md) also requires a deterministic M1/M2 comparison and upstream ISA runs both with and without stalls. Neither `make test` nor successful ELF generation signs off Gate G.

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

Configuration files live under `kv32-rv32ia/`.

- `kv32-rv32ia.yaml` — UDB description of the DUT and inherited M1 ISA choices.
- `sail.json` — reference configuration. Check privilege modes, CSR rules, reservations and MMIO against the [M2 contract](../docs/kv32-m2-design-spec.md); equivalence is not assumed.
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
make docker-riscv-tests      # compile and run the selected RV32I/A/C and machine tests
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
it as `/work/kv32/build/custom-docker`.
ISA ELFs and their manifest are under `riscv-tests/`; ACT4 ELFs are under
`act/act-work/generate-*/kv32-rv32ia/elfs/`. Use the exact directory printed by the current run. Containers run as the invoking user's UID/GID.
`EXTENSIONS=I` narrows ACT4 builds; `RISCV_TESTS_ARGS="--filter rv32ua"` narrows
ISA execution. `TOOLCHAIN_IMAGE` selects a different image tag and
`DOCKER_BUILD_ARGS` passes optional image build flags. Build the image again
after changing the pinned ACT4 submodule.

The image includes the ACT4 environment and UDB cache. The Makefile verifies the pinned ACT checkout and runs generation in a fresh source archive under `ACT_WORKDIR`, not in the submodule itself. Use a fresh output directory per run. The ELF loader accepts `EF_RISCV_RVC`; do not patch upstream sources or flags to bypass validation. Filtered or ELF-only runs are not full-suite results.

## Running natively

```sh
make arch-test        # generate ELFs, build the ACT-specific simulator and run the suite
# Alternative for generation only: make arch-test-elfs
```

Install a host-native GCC 15+ toolchain providing `riscv32-unknown-elf-gcc` and
`riscv32-unknown-elf-objdump` on PATH, along with Sail and the ACT4 Python/Ruby
dependencies. The upstream prebuilt archive above is Linux amd64, not macOS ARM64.
Firmware and riscv-tests use GNU GCC/binutils as well. Use `make docker-firmware`
and `make docker-test` to avoid installing a cross compiler on the host.
The unmodified upstream riscv-tests flow uses GNU tools.

`make arch-test` already generates its own fresh ELFs; running `arch-test-elfs` first is unnecessary. Optional: `EXTENSIONS=I`, `DEPS_DIR=...`, `BUILD_DIR=...`. An ACT pass requires successful process exit, a matching M2 summary with `tohost=1` and the expected pin-decoded UART success record. An older `Sm_mcause-00.elf` deviation is not permission to exempt new ELFs by name. Review the actual failure signature, test identity and `mcause` contract.

## Sail differential test (`make sail-diff`)

This is a separate native replay of an explicit, successful M2 regression. Use the same checkout, execution environment and `BUILD_DIR` for both steps. The default native `SAIL_DIR` is `deps/sail-0.16`; `make deps-init` does not install it.

```bash
mkdir -p build
B=$(mktemp -d "$PWD/build/sail-XXXXXXXX")
make test BUILD_DIR="$B" FIRMWARE_OUT="$B/firmware"
# Set RESULTS_JSON to the exact results.json printed by this run.
make sail-diff BUILD_DIR="$B" RESULTS_JSON="${RESULTS_JSON:?set the current results path}"
```

Keep the simulator, build manifest, report seal, per-case ELF, summary and Trace together. Do not select a report by modification time or transplant it between builds. Compare events rather than cycles; record skipped inputs, partial coverage and any termination divergence separately. A startup stub that changes guest-visible RAM is not proof of an identical initial image. Check the [Gate G requirements](../docs/kv32-m2-gate-g-closure-task.md) before interpreting the run. Historical M1 counts are not M2 acceptance criteria.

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

The runner builds physical (`-p-`) RV32I, RV32A, RV32C and applicable machine tests
with the unmodified upstream `env/p` and linker script, using RV32IA+Zicsr (RV32IAC+Zicsr for `rv32uc`),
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

Use each run's manifest and `results.json` to establish coverage. Zero-wait and stalled runs must identify the same simulator and test inputs when used as a pair. The `rv32uc` group uses `rv32iac_zicsr`.

Runner unit tests: `python3 -m unittest discover -s tests -p 'test_riscv_tests.py'`.
