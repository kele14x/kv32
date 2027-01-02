# KV32

A compact **RV32IAC + Zicsr** machine-mode-only RISC-V processor in SystemVerilog, targeting simulation with Verilator and FPGA bring-up on the Terasic DE25-Nano (Agilex 5).

The default core is the **M2** 3-stage elastic pipeline (`IFU → EXU → Commit` with dedicated `LSU`, `CSR`, dual PMA, and a single-outstanding `Mem Arbiter`).

## Quick Start

### Native checks (Verilator + Python 3)

```sh
make lint m2-test ram-test peripheral-test compressed-test review-fix-unit
```

### Docker toolchain workflow (recommended for full suites)

Requires Docker with `linux/amd64` support (emulated automatically on Apple Silicon via OrbStack / Docker Desktop).

```sh
make docker-toolchains                                      # init submodules and build kv32-toolchains:local
make docker-test                                            # full in-repo regression + GNU firmware
make docker-riscv-tests                                     # upstream RV32I/A/C tests
make docker-arch-test                                       # ACT4 architectural tests (Sail 0.16 reference)
make docker-gate-g BUILD_DIR="$PWD/build/gate-g-run"        # offline multi-track Gate G ledger (fresh dir)
make docker-fpga-prep                                       # generate DE25-Nano board firmware and Quartus inputs
```

All build and test outputs stay under the git-ignored `build/` directory. See [docs/tools.md](docs/tools.md) for full tool requirements and overrides.

## Repository Layout

| Path | Contents |
|---|---|
| `rtl/` | SystemVerilog RTL (`kv32_platform`, `kv32_core`, M2 pipeline, MMIO, RAM) |
| `sim/` | Verilator C++ harness and SystemVerilog module/pipeline testbenches |
| `tests/` | Regression suite, M1/M2 diff, Sail diff, `riscv-tests`, ACT4, and Gate G runners |
| `firmware/` | Bare-metal boot firmware (`start.S`, `main.c`, `link.ld`) — see [firmware/README.md](firmware/README.md) |
| `arch-test/` | ACT4 UDB/Sail config and pinned deviations — see [arch-test/README.md](arch-test/README.md) |
| `fpga/de25_nano/` | DE25-Nano constraints, Reset Release wrapper, and bring-up notes — see [fpga/de25_nano/README.md](fpga/de25_nano/README.md) |
| `config/` | Platform configuration (`platform.json`) and Sail Gate G overrides |
| `docs/` | Specifications, toolchain guide, Gate G brief, and known issues |

## Documentation

- [M2 Design Spec](docs/kv32-m2-design-spec.md) — current pipeline contract (D01–D08 finalized, D09 deferred)
- [M1 Design Spec](docs/kv32-m1-design-spec.md) — inherited ISA, CSR, PMA, MMIO, and ABI rules (`6634fdb`)
- [Tools & Environment](docs/tools.md) — Docker and native prerequisites
- [Gate G Closure Task](docs/kv32-m2-gate-g-closure-task.md) — architectural verification closure criteria
- [Known Issues](docs/known-issues.md) — current Gate G, Gate H, and D09 status summary
