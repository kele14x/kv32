# RV32IA execution milestone; build products stay out of git.
PYTHON ?= python3
VERILATOR ?= verilator
# Honor CXX from the environment or command line; replace only make's built-in default.
ifeq ($(origin CXX),default)
CXX := clang++
endif
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PLATFORM_CONFIG ?= $(ROOT)/config/platform.json
# Hash the source path and configuration contents for the default build directory:
# repeated make runs reuse it until the configuration changes. Parsing this Makefile creates no directories.
ifndef BUILD_DIR
BUILD_DIR := $(shell $(PYTHON) -c "import hashlib,os,sys,tempfile; h=hashlib.sha256(); h.update(sys.argv[1].encode()); h.update(open(sys.argv[2],'rb').read()); print(os.path.join(tempfile.gettempdir(), 'kv32-build-' + h.hexdigest()[:12]))" "$(ROOT)" "$(PLATFORM_CONFIG)")
endif
BUILD_DIR := $(abspath $(BUILD_DIR))
GEN_DIR := $(BUILD_DIR)/generated
OBJ_DIR := $(BUILD_DIR)/obj
RTL := $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_csr.sv $(ROOT)/rtl/kv32_core.sv $(ROOT)/rtl/kv32_pma.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/rtl/kv32_platform.sv $(ROOT)/sim/kv32_sim_top.sv
VFLAGS := --assert -Wall --top-module kv32_sim_top -I$(GEN_DIR)
# Warnings in Verilator-generated code and runtime headers are outside our control;
# apply strict -Werror checks only to handwritten main.cpp, using -isystem to exclude runtime header warnings.
VERILATOR_ROOT_DIR = $(shell $(VERILATOR) --getenv VERILATOR_ROOT)
MAIN_CHECK_FLAGS = -std=c++17 -fsyntax-only -Wall -Wextra -Werror -I$(GEN_DIR) -I$(OBJ_DIR) -isystem $(VERILATOR_ROOT_DIR)/include -isystem $(VERILATOR_ROOT_DIR)/include/vltstd

.PHONY: all help configure viewer-config lint build test peripheral-test ram-test sail-diff arch-test-elfs arch-test riscv-tests-fetch riscv-tests-elfs riscv-tests firmware syn-check fpga-prep
all: test

help:
	@printf '%s\n' 'make viewer-config: refresh the in-tree RTL viewer header (Python only)' 'make lint: strict RTL lint with assertions' 'make build: build the Verilator simulator' 'make test: run RV32IA, CSR, interrupt, MMIO and UART regressions' 'make peripheral-test: direct peripheral backpressure, reset and UART waveform tests' 'make deps-init: initialize pinned third-party Git submodules' 'make docker-toolchains: build the GCC/Sail/ACT4 toolchain image' 'make docker-test-elfs: build riscv-tests and ACT4 ELFs in Docker' 'make docker-riscv-tests / docker-arch-test: build and run suites in Docker' 'make riscv-tests-fetch: initialize the pinned upstream ISA submodule' 'make riscv-tests: build and run upstream RV32I/A and applicable machine tests' 'Optional BUILD_DIR=/absolute/external/path; default is $(BUILD_DIR)' 'Optional PLATFORM_CONFIG=/path/to/platform.json; default is config/platform.json' 'misa advertises I+A. Synthesizable RAM, synthesis validation, Sail/ACT4 and FPGA integration remain pending.'

viewer-config:
	$(PYTHON) "$(ROOT)/tools/configure.py" --viewer --config "$(PLATFORM_CONFIG)"

configure:
	$(PYTHON) "$(ROOT)/tools/configure.py" --build-dir "$(BUILD_DIR)" --config "$(PLATFORM_CONFIG)" --verilator "$(VERILATOR)" --cxx "$(CXX)" --vflags "$(VFLAGS)"

lint: configure
	$(VERILATOR) --lint-only $(VFLAGS) $(RTL)

build: configure
	$(VERILATOR) --cc --exe --build $(VFLAGS) -j 2 --Mdir "$(OBJ_DIR)" -MAKEFLAGS "CXX=$(CXX)" -CFLAGS "-std=c++17 -I$(GEN_DIR)" $(RTL) "$(ROOT)/sim/main.cpp" -o kv32_sim
	$(CXX) $(MAIN_CHECK_FLAGS) "$(ROOT)/sim/main.cpp"
	@printf 'Simulator: %s\n' "$(OBJ_DIR)/kv32_sim"

peripheral-test: configure
	$(VERILATOR) --binary --timing --assert -Wall --top-module kv32_mmio_tb -I$(GEN_DIR) --Mdir "$(BUILD_DIR)/mmio_tb" -CFLAGS "-std=c++20" -MAKEFLAGS "CXX=$(CXX)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/sim/kv32_mmio_tb.sv
	"$(BUILD_DIR)/mmio_tb/Vkv32_mmio_tb"

ram-test: configure
	$(VERILATOR) --binary --timing --assert -Wall -Wno-UNUSEDPARAM -Wno-DECLFILENAME --top-module kv32_ram_tb -I$(GEN_DIR) --Mdir "$(BUILD_DIR)/ram_tb" -CFLAGS "-std=c++20" -MAKEFLAGS "CXX=$(CXX)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_ram.sv $(ROOT)/sim/kv32_ram_tb.sv
	"$(BUILD_DIR)/ram_tb/Vkv32_ram_tb"

test: build peripheral-test ram-test firmware
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)"
	@printf 'Results: see the per-run JSON path above.\nTools: %s\n' "$(BUILD_DIR)/tool_versions.json"

# Sail differential test over the regression fixtures of the last `make test`
# in this BUILD_DIR. Requires deps/sail-0.16 (see arch-test/README.md).
sail-diff:
	$(PYTHON) "$(ROOT)/tests/run_sail_diff.py" --results "$$(ls -t "$(BUILD_DIR)"/rv32ia-*/results.json | head -1)" --sail "$(SAIL_DIR)/bin/sail_riscv_sim" --build-dir "$(BUILD_DIR)"

# ---- Bare-metal boot firmware (LLVM + lld) ----
firmware:
	PATH="$(LLD_BIN_DIR):$(PATH)" $(MAKE) -C "$(ROOT)/firmware" LLVM_PREFIX="$(LLVM_PREFIX)" BOARD=0

# ---- Synthesis preparation (Gate F: DE25-Nano / Quartus Pro) ----
# Generic synthesis check via sv2v + yosys (Docker image local/eda-tools:arm64
# or a native yosys): no latches, TRACE_EN pruning, cell/FF counts.
SYN_OUT ?= $(BUILD_DIR)/syn
DOCKER_IMAGE ?= local/eda-tools:arm64
syn-check: configure
	mkdir -p "$(SYN_OUT)"
	sv2v -DSYNTHESIS -I"$(GEN_DIR)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_csr.sv $(ROOT)/rtl/kv32_core.sv $(ROOT)/rtl/kv32_pma.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/rtl/kv32_platform.sv $(ROOT)/rtl/kv32_ram.sv > "$(SYN_OUT)/kv32.v"
	docker run --rm -v "$(SYN_OUT):/w" $(DOCKER_IMAGE) sh -c 'for t in 1 0; do /opt/eda/yosys/bin/yosys -q -p "read_verilog /w/kv32.v; chparam -set TRACE_EN $$t kv32_platform; synth -top kv32_platform -flatten; tee -o /w/flat-$$t.txt stat; check -assert" > /w/flat-$$t.log 2>&1 || exit 1; done'
	@! grep -qi dlatch "$(SYN_OUT)"/flat-*.txt || { echo "SYN FAIL: latches inferred"; exit 1; }
	@printf 'synthesis check ok (no latches); reports: %s/flat-{1,0}.txt\n' "$(SYN_OUT)"

fpga-prep:
	$(PYTHON) "$(ROOT)/fpga/de25_nano/build.py" --prep-only --board --llvm-prefix "$(LLVM_PREFIX)"

# Restore the bench firmware variant after fpga-prep (board variant skips MEI).
firmware-bench:
	PATH="$(LLD_BIN_DIR):$(PATH)" $(MAKE) -C "$(ROOT)/firmware" LLVM_PREFIX="$(LLVM_PREFIX)" BOARD=0 -B

# NOTE: on this machine, newly linked binaries under /tmp are killed by an
# endpoint-security policy (SIGKILL); build under the workspace instead:
#   make test BUILD_DIR=/Users/kele/Workspaces/kv32/deps/build
# (any directory outside /tmp that the policy allows works).

# ---- ACT4 architectural tests (riscv-arch-test + Sail) ----
# Pinned source dependencies live in deps/ as Git submodules.
DEPS_DIR ?= $(ROOT)/deps
ARCH_TEST_DIR ?= $(DEPS_DIR)/riscv-arch-test
SAIL_DIR ?= $(DEPS_DIR)/sail-0.16
LLVM_PREFIX ?= /opt/homebrew/opt/llvm
LLD_BIN_DIR ?= /opt/homebrew/bin
ACT_CONFIG := $(ROOT)/arch-test/kv32-rv32ia
ACT_BUILD_DIR ?= $(BUILD_DIR)-act
ACT_WORKDIR ?= $(ACT_BUILD_DIR)/act-work
ACT_PATH := $(SAIL_DIR)/bin:$(PATH)
EXTENSIONS ?=
ACT_JOBS ?= 4
ACT_MAKE_ARGS ?=

arch-test-elfs:
	cd "$(ARCH_TEST_DIR)" && PATH="$(ACT_PATH)" $(MAKE) CONFIG_FILES="$(ACT_CONFIG)/test_config.yaml" WORKDIR="$(ACT_WORKDIR)" JOBS="$(ACT_JOBS)" $(if $(EXTENSIONS),EXTENSIONS=$(EXTENSIONS)) $(ACT_MAKE_ARGS)

arch-test: arch-test-elfs
	$(MAKE) build PLATFORM_CONFIG="$(ACT_CONFIG)/platform.json" BUILD_DIR="$(ACT_BUILD_DIR)"
	PATH="$(ACT_PATH)" $(PYTHON) "$(ROOT)/tests/run_arch_tests.py" --sim "$(ACT_BUILD_DIR)/obj/kv32_sim" --elf-dir "$(ACT_WORKDIR)/kv32-rv32ia/elfs" --build-dir "$(ACT_BUILD_DIR)" --act-dir "$(ARCH_TEST_DIR)" --sail "$(SAIL_DIR)/bin/sail_riscv_sim"

RISCV_TESTS_DIR ?= $(DEPS_DIR)/riscv-tests
RISCV_TESTS_ARGS ?=
RISCV_TESTS_COMPILER ?= clang
CROSS_COMPILE ?= riscv32-unknown-elf-

.PHONY: deps-init
deps-init:
	git submodule update --init --recursive -- deps/riscv-tests deps/riscv-arch-test

riscv-tests-fetch:
	git submodule update --init --recursive -- deps/riscv-tests

riscv-tests-elfs:
	$(PYTHON) "$(ROOT)/tests/run_riscv_tests.py" build --riscv-tests-dir "$(RISCV_TESTS_DIR)" --build-dir "$(BUILD_DIR)" $(if $(filter gcc,$(RISCV_TESTS_COMPILER)),--gcc "$(CROSS_COMPILE)gcc" --nm "$(CROSS_COMPILE)nm",--clang "$(LLVM_PREFIX)/bin/clang" --lld "$(LLD_BIN_DIR)/ld.lld" --nm "$(LLVM_PREFIX)/bin/llvm-nm")

riscv-tests: build riscv-tests-elfs
	$(PYTHON) "$(ROOT)/tests/run_riscv_tests.py" run --manifest "$(BUILD_DIR)/riscv-tests/manifest.json" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)" $(RISCV_TESTS_ARGS)

TOOLCHAIN_IMAGE ?= kv32-toolchains:local
DOCKER ?= docker
DOCKER_BUILD_ARGS ?=
DOCKER_BUILD_DIR ?= $(ROOT)-docker-build
DOCKER_BUILD_DIR := $(abspath $(DOCKER_BUILD_DIR))
DOCKER_RUN_ARGS ?=

.PHONY: docker-toolchains docker-test-elfs docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test
docker-toolchains: deps-init
	$(DOCKER) build --pull --platform linux/amd64 $(DOCKER_BUILD_ARGS) -t "$(TOOLCHAIN_IMAGE)" -f "$(ROOT)/Dockerfile" "$(ROOT)"

docker-test-elfs: docker-riscv-tests-elfs docker-arch-test-elfs

docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test:
	mkdir -p "$(DOCKER_BUILD_DIR)/home"
	$(DOCKER) run --rm --platform linux/amd64 --user "$$(id -u):$$(id -g)" $(DOCKER_RUN_ARGS) \
		-v "$(ROOT):/work/kv32" -v "$(DOCKER_BUILD_DIR):/build" \
		-e HOME=/build/home -w /work/kv32 "$(TOOLCHAIN_IMAGE)" \
		make $(patsubst docker-%,%,$@) BUILD_DIR=/build ACT_BUILD_DIR=/build/act \
		SAIL_DIR=/opt/sail \
		CXX=g++ RISCV_TESTS_COMPILER=gcc CROSS_COMPILE="$(CROSS_COMPILE)" \
		ACT_MAKE_ARGS='MISE= UV=' ACT_JOBS="$(ACT_JOBS)" EXTENSIONS="$(EXTENSIONS)" \
		RISCV_TESTS_ARGS="$(RISCV_TESTS_ARGS)"
