# KV32 tools and environment requirements

This summarizes the current [Dockerfile](Dockerfile), [Makefile](Makefile),
[firmware build](firmware/Makefile), and pinned upstream test dependencies.
Firmware compilation and Verilator simulation run inside Docker.

## Requirements by workflow

| Workflow | Tools required on the host | Tools supplied by Docker |
|---|---|---|
| `make viewer-config` | Python 3, GNU Make | None |
| `make docker-toolchains` | Docker host prerequisites below | Builds the GNU/Sail/ACT4 toolchain image |
| `make docker-firmware` | Docker host prerequisites below | GNU cross-GCC/binutils |
| `make docker-test` | Docker host prerequisites below | GNU cross-GCC/binutils, G++, Verilator, Python |
| `make docker-riscv-tests` | Docker host prerequisites below | GNU cross-GCC/binutils, G++, Verilator, Python |
| `make docker-arch-test` | Docker host prerequisites below | GNU cross-GCC/binutils, G++, Verilator, Sail, ACT4 Python/Ruby dependencies |
| `make docker-test-elfs` | Docker host prerequisites below | GNU cross-GCC/binutils, Sail, ACT4 Python/Ruby dependencies |
| `make syn-check` | Python 3, GNU Make, host `sv2v`, Docker and a separately prepared Yosys image | Yosys from `local/eda-tools:arm64`, not the toolchain image |
| `make docker-fpga-prep` / FPGA compilation | Docker host prerequisites; Quartus Prime Pro 25.1+ on the compilation/programming machine | GNU cross-GCC/binutils and Python for preparation |

## Docker environment

### Host prerequisites

- A working Docker-compatible engine and `docker` CLI, with bind mounts enabled
  for the repository. Docker Desktop or OrbStack can provide this on macOS.
- Support for **Linux amd64** containers. Both build and run targets explicitly
  use `--platform linux/amd64`; ARM64/Apple Silicon hosts need amd64 emulation.
- Git, GNU Make, Python 3 and standard Unix shell utilities, including `id`.
  Python is needed even for Docker Make targets because the top-level Makefile
  computes its default build directory on the host.
- Network access during initial setup/build for Git submodules, Ubuntu APT,
  GitHub release downloads, Python packages and Ruby gems.

### Base image and installed system packages

| Setting | Current value |
|---|---|
| Base image | `ubuntu:24.04` |
| Required image architecture | `linux/amd64`; other architectures are rejected by the Dockerfile |
| Built image tag | `kv32-toolchains:local` (override with `TOOLCHAIN_IMAGE`) |
| Container working directory | `/work/kv32` |
| Host build output | `build/docker/` (override with `DOCKER_BUILD_DIR`, still under `build/`) |
| Container user | Invoking host user's UID/GID |

The Dockerfile installs the following explicit APT packages with
`--no-install-recommends`:

| Purpose | Packages |
|---|---|
| Container compiler/build tools | `build-essential`, `pkg-config` |
| Downloads, source control and archive inspection | `ca-certificates`, `curl`, `file`, `git`, `xz-utils` |
| Python runtime and virtual environments | `python3`, `python3-venv` |
| Ruby runtime and native gem build support | `ruby`, `ruby-dev` |
| RTL simulation | `verilator` |
| Toolchain/runtime libraries and development headers | `libffi-dev`, `libgmp-dev`, `libmpc3`, `libmpfr6`, `libssl-dev`, `libyaml-dev`, `zlib1g-dev` |

The base tag is not digest-pinned, and APT package versions are not pinned.
They come from the live Ubuntu 24.04 repositories; do not treat their versions
as fixed by this document.

### Additional toolchains and packages

| Tool/package | Version or requirement | Location / purpose |
|---|---|---|
| G++ | Ubuntu APT package; C++17 for the simulator, C++20 for timed testbenches | Compiles Verilator-generated C++ and the simulator driver inside Docker |
| Verilator | Ubuntu APT package, with `--timing` support | RTL lint and simulator/testbench model generation inside Docker |
| GNU RISC-V bare-metal toolchain | Upstream `riscv-collab/riscv-gnu-toolchain` release `2026.12.25`; archive `riscv32-elf-ubuntu-24.04-gcc.tar.xz` | `/opt/riscv`; provides `riscv32-unknown-elf-gcc` and GNU binutils |
| Cross-GCC / binutils | Documented verified release reports GCC `16.1.0`, binutils `2.47.20260726`; build requires GCC **15+** | Compile/link/inspect RV32IA + Zicsr, ILP32 test ELFs |
| Sail RISC-V model | `0.16`, Linux x86_64 release | `/opt/sail/bin/sail_riscv_sim`; architectural reference model |
| uv | `0.13.10` | `/opt/uv/bin/uv`; installs ACT4's locked Python workspace |
| ACT4 Python workspace | `act` `0.3.0`, `testgen` `0.5.0`, `covergroupgen` `0.2.0`; Python **3.10+** | `/opt/act4/.venv`; installed using `uv sync --frozen --no-dev` |
| ACT4 Python runtime dependencies | `pydantic`, `pyjson5`, `rich`, `ruamel-yaml`, `typer`, plus transitive dependencies | Exact resolved versions are in the submodule's `uv.lock` |
| Bundler | `4.1.1` | Installs the locked UDB Ruby dependencies |
| UDB Ruby packages | `udb` `0.1.18`, `udb-gen` `0.1.17`, `udb_helpers` `0.1.4`, `idlc` `0.1.8` | ACT4 `framework/src/act/data/Gemfile` and `Gemfile.lock` |
| UDB binary cache | Installed during image setup | `/opt/udb-cache`; avoids runtime binary-dependency downloads |

GNU and Sail release archives are SHA-256 verified by the Dockerfile. The image
also checks the cross-compiler target/version, Sail version, Verilator and ACT4,
and compiles a small RV32 ELF during the build.

The simulator uses the image's `g++`, not the RISC-V cross compiler. Docker test
runners use the image's ACT4 virtual environment with `MISE= UV=`; they do not
reuse a host virtual environment in the mounted submodule. Firmware, riscv-tests
and ACT4 use **GNU GCC/binutils**.
`make docker-firmware`, `make docker-test` and `make docker-fpga-prep` run the
GNU firmware workflow inside the toolchain image.

### Docker commands

Run from the repository root:

```sh
make docker-toolchains          # initializes submodules and builds the image
make docker-test                # full regression with GNU-built firmware
make docker-firmware            # GNU firmware build and image audit
make docker-fpga-prep           # board firmware and FPGA input generation
make docker-test-elfs           # builds both upstream suites' ELFs
make docker-riscv-tests-elfs    # builds only riscv-tests ELFs
make docker-arch-test-elfs      # builds only ACT4 ELFs
make docker-riscv-tests         # builds and runs riscv-tests
make docker-arch-test           # builds and runs ACT4
```

Rebuild the image after changing the pinned ACT4 submodule. Additional settings
include `DOCKER`, `DOCKER_BUILD_ARGS`, `DOCKER_RUN_ARGS`, `ACT_JOBS`, `EXTENSIONS`
and `RISCV_TESTS_ARGS`.

KV32 implements integer RV32C and accepts the `EF_RISCV_RVC` ELF flag. The
upstream ISA regression includes `rv32uc` and mixed-width fetch tests; unsupported
float/RVE/TSO ELF flags remain rejected. Successful ACT4 ELF compilation does not
by itself imply a passing architectural regression. See [ACT4 documentation](arch-test/README.md).

## Build outputs

Docker regression outputs use `build/docker/`; bench firmware is written to
`build/firmware/bench/`, and FPGA preparation writes to `build/fpga/de25_nano/`.
Resolved simulator/compiler versions are recorded in `build/docker/tool_versions.json`.

## Optional synthesis and FPGA tools

- `make syn-check` requires **host sv2v** and a separate Docker image providing
  `/opt/eda/yosys/bin/yosys`. The default is `local/eda-tools:arm64`; override with
  `DOCKER_IMAGE`. The repository does not define that image's base or build recipe,
  and it is not built by `make docker-toolchains`. Existing synthesis evidence
  used **Yosys 0.69**.
- `make docker-fpga-prep` uses the image's Python, Make and GNU cross toolchain.
- Full DE25-Nano compilation/programming requires **Quartus Prime Pro 25.1+**
  (`quartus_sh`, `quartus_pgm`) on a supported Linux/Windows machine. Quartus does
  not support macOS. See [FPGA documentation](fpga/de25_nano/README.md).
