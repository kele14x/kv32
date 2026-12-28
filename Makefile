# RV32IA execution milestone; build products stay out of git.
PYTHON ?= python3
VERILATOR ?= verilator
# Honor CXX from the environment or command line; replace only make's built-in default.
ifeq ($(origin CXX),default)
CXX := clang++
endif
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PLATFORM_CONFIG ?= $(ROOT)/config/platform.json
# Separate configurations without overwriting generated headers from earlier builds.
ifndef BUILD_DIR
BUILD_DIR := $(shell $(PYTHON) -c "import hashlib,os,sys; h=hashlib.sha256(); h.update(sys.argv[1].encode()); h.update(open(sys.argv[2],'rb').read()); print(os.path.join(sys.argv[1], 'build', 'native-' + h.hexdigest()[:12]))" "$(ROOT)" "$(PLATFORM_CONFIG)")
endif
BUILD_DIR := $(abspath $(BUILD_DIR))
GEN_DIR := $(BUILD_DIR)/generated
OBJ_DIR := $(BUILD_DIR)/obj
RTL := $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_csr.sv $(ROOT)/rtl/kv32_compressed.sv $(ROOT)/rtl/kv32_core.sv $(ROOT)/rtl/kv32_pma.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/rtl/kv32_platform.sv $(ROOT)/sim/kv32_sim_top.sv
VFLAGS := --assert -Wall --top-module kv32_sim_top -I$(GEN_DIR)
# Warnings in Verilator-generated code and runtime headers are outside our control;
# apply strict -Werror checks only to handwritten main.cpp, using -isystem to exclude runtime header warnings.
VERILATOR_ROOT_DIR = $(shell $(VERILATOR) --getenv VERILATOR_ROOT)
MAIN_CHECK_FLAGS = -std=c++17 -fsyntax-only -Wall -Wextra -Werror -I$(GEN_DIR) -I$(OBJ_DIR) -isystem $(VERILATOR_ROOT_DIR)/include -isystem $(VERILATOR_ROOT_DIR)/include/vltstd

.PHONY: all help configure viewer-config lint build test compressed-test peripheral-test ram-test sail-diff arch-test-elfs arch-test riscv-tests-fetch riscv-tests-elfs riscv-tests firmware syn-check fpga-prep
all: test

help:
	@printf '\n%s\n' 'KV32 build and test tools' 'Usage: make <target> [VARIABLE=value ...]'
	@printf '\n%s\n' 'Docker workflow (recommended)'
	@printf '  %-26s %s\n' \
		'docker-toolchains'       'Initialize dependencies and build the GNU/Sail/ACT4 image' \
		'docker-test'             'Run the full regression with GNU-built firmware' \
		'docker-firmware'         'Compile and audit bare-metal firmware' \
		'docker-test-elfs'        'Compile both upstream test suites' \
		'docker-riscv-tests'      'Compile and run upstream RV32I/A/C tests' \
		'docker-riscv-tests-elfs' 'Compile upstream RV32I/A/C tests only' \
		'docker-arch-test'        'Compile and run ACT4 architectural tests' \
		'docker-arch-test-elfs'   'Compile ACT4 architectural tests only' \
		'docker-fpga-prep'        'Prepare board firmware and FPGA inputs'
	@printf '\n%s\n' 'Setup and configuration'
	@printf '  %-26s %s\n' \
		'help'                   'Show this help' \
		'deps-init'              'Initialize pinned third-party Git submodules' \
		'riscv-tests-fetch'      'Initialize the pinned riscv-tests submodule' \
		'viewer-config'          'Generate the RTL viewer header (Python only)'
	@printf '\n%s\n' 'Native builds and tests'
	@printf '  %-26s %s\n' \
		'configure'              'Generate platform headers and record tool versions' \
		'lint'                   'Run strict RTL lint with assertions' \
		'build'                  'Build the Verilator simulator' \
		'test (default)'         'Run the full regression and firmware boot tests' \
		'peripheral-test'        'Test peripheral backpressure, reset and UART waveforms' \
		'ram-test'               'Test RAM access lanes, backpressure and reset' \
		'compressed-test'        'Exhaustively test compressed instruction expansion' \
		'firmware'               'Compile and audit firmware with GNU tools' \
		'firmware-bench'         'Alias for firmware' \
		'riscv-tests'            'Compile and run upstream RV32I/A/C tests' \
		'riscv-tests-elfs'       'Compile upstream RV32I/A/C tests only' \
		'arch-test'              'Compile and run ACT4 architectural tests' \
		'arch-test-elfs'         'Compile ACT4 architectural tests only' \
		'sail-diff'              'Compare the latest regression fixtures against Sail'
	@printf '\n%s\n' 'Synthesis and FPGA preparation'
	@printf '  %-26s %s\n' \
		'syn-check'              'Run generic synthesis checks with sv2v and Docker Yosys' \
		'fpga-prep'              'Prepare board firmware and FPGA inputs natively'
	@printf '\n%s\n' 'Common overrides'
	@printf '  %-26s %s\n' \
		'TOOLCHAIN_IMAGE'        '$(TOOLCHAIN_IMAGE)' \
		'DOCKER_BUILD_DIR'       '$(DOCKER_BUILD_DIR)' \
		'BUILD_DIR'              '$(BUILD_DIR)' \
		'PLATFORM_CONFIG'        '$(PLATFORM_CONFIG)' \
		'ACT_JOBS'               '$(ACT_JOBS)' \
		'EXTENSIONS'             'Limit ACT4 extensions, for example EXTENSIONS=I' \
		'RISCV_TESTS_ARGS'       'Pass runner options, for example --filter rv32ua'
	@printf '\n%s\n\n' 'Build outputs stay under build/. See TOOLS.md for requirements.'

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

compressed-test: configure
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --compressed-vectors "$(BUILD_DIR)/compressed-vectors.hex"
	$(VERILATOR) --binary --timing --assert -Wall --top-module kv32_compressed_tb --Mdir "$(BUILD_DIR)/compressed_tb" -MAKEFLAGS "CXX=$(CXX)" $(ROOT)/rtl/kv32_compressed.sv $(ROOT)/sim/kv32_compressed_tb.sv
	"$(BUILD_DIR)/compressed_tb/Vkv32_compressed_tb" +vectors="$(BUILD_DIR)/compressed-vectors.hex"

test: build compressed-test peripheral-test ram-test firmware
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)"
	@printf 'Results: see the per-run JSON path above.\nTools: %s\n' "$(BUILD_DIR)/tool_versions.json"

# Sail differential test over the regression fixtures of the last `make test`
# in this BUILD_DIR. Requires deps/sail-0.16 (see arch-test/README.md).
sail-diff:
	$(PYTHON) "$(ROOT)/tests/run_sail_diff.py" --results "$$(ls -t "$(BUILD_DIR)"/rv32ia-*/results.json | head -1)" --sail "$(SAIL_DIR)/bin/sail_riscv_sim" --build-dir "$(BUILD_DIR)"

# ---- Bare-metal boot firmware (GNU GCC/binutils) ----
firmware:
	$(MAKE) -C "$(ROOT)/firmware" CROSS_COMPILE="$(CROSS_COMPILE)" BOARD=0 OUT="$(ROOT)/build/firmware/bench" -B

# ---- Synthesis preparation (Gate F: DE25-Nano / Quartus Pro) ----
# Generic synthesis check via sv2v + yosys (Docker image local/eda-tools:arm64
# or a native yosys): no latches, TRACE_EN pruning, cell/FF counts.
SYN_OUT ?= $(BUILD_DIR)/syn
DOCKER_IMAGE ?= local/eda-tools:arm64
syn-check: configure
	mkdir -p "$(SYN_OUT)"
	sv2v -DSYNTHESIS -I"$(GEN_DIR)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_csr.sv $(ROOT)/rtl/kv32_compressed.sv $(ROOT)/rtl/kv32_core.sv $(ROOT)/rtl/kv32_pma.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/rtl/kv32_platform.sv $(ROOT)/rtl/kv32_ram.sv > "$(SYN_OUT)/kv32.v"
	docker run --rm -v "$(SYN_OUT):/w" $(DOCKER_IMAGE) sh -c 'for t in 1 0; do /opt/eda/yosys/bin/yosys -q -p "read_verilog /w/kv32.v; chparam -set TRACE_EN $$t kv32_platform; synth -top kv32_platform -flatten; tee -o /w/flat-$$t.txt stat; check -assert" > /w/flat-$$t.log 2>&1 || exit 1; done'
	@! grep -qi dlatch "$(SYN_OUT)"/flat-*.txt || { echo "SYN FAIL: latches inferred"; exit 1; }
	@printf 'synthesis check ok (no latches); reports: %s/flat-{1,0}.txt\n' "$(SYN_OUT)"

fpga-prep:
	$(PYTHON) "$(ROOT)/fpga/de25_nano/build.py" --prep-only --board --cross-compile "$(CROSS_COMPILE)"

firmware-bench: firmware

# ---- ACT4 architectural tests (riscv-arch-test + Sail) ----
# Pinned source dependencies live in deps/ as Git submodules.
DEPS_DIR ?= $(ROOT)/deps
ARCH_TEST_DIR ?= $(DEPS_DIR)/riscv-arch-test
SAIL_DIR ?= $(DEPS_DIR)/sail-0.16
ACT_CONFIG := $(ROOT)/arch-test/kv32-rv32ia
ACT_BUILD_DIR ?= $(BUILD_DIR)/act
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
CROSS_COMPILE ?= riscv32-unknown-elf-

.PHONY: deps-init
deps-init:
	git submodule update --init --recursive -- deps/riscv-tests deps/riscv-arch-test

riscv-tests-fetch:
	git submodule update --init --recursive -- deps/riscv-tests

riscv-tests-elfs:
	$(PYTHON) "$(ROOT)/tests/run_riscv_tests.py" build --riscv-tests-dir "$(RISCV_TESTS_DIR)" --build-dir "$(BUILD_DIR)" --gcc "$(CROSS_COMPILE)gcc" --nm "$(CROSS_COMPILE)nm"

riscv-tests: build riscv-tests-elfs
	$(PYTHON) "$(ROOT)/tests/run_riscv_tests.py" run --manifest "$(BUILD_DIR)/riscv-tests/manifest.json" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)" $(RISCV_TESTS_ARGS)

TOOLCHAIN_IMAGE ?= kv32-toolchains:local
DOCKER ?= docker
DOCKER_BUILD_ARGS ?=
DOCKER_BUILD_DIR ?= $(ROOT)/build/docker
DOCKER_BUILD_DIR := $(abspath $(DOCKER_BUILD_DIR))
DOCKER_RUN_ARGS ?=

$(foreach output,$(BUILD_DIR) $(ACT_BUILD_DIR) $(ACT_WORKDIR) $(SYN_OUT) $(DOCKER_BUILD_DIR),$(if $(filter $(ROOT)/build $(ROOT)/build/%,$(abspath $(output))),,$(error Build outputs must be under $(ROOT)/build: $(output))))

.PHONY: docker-toolchains docker-test docker-firmware docker-fpga-prep docker-test-elfs docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test
docker-toolchains: deps-init
	$(DOCKER) build --pull --platform linux/amd64 $(DOCKER_BUILD_ARGS) -t "$(TOOLCHAIN_IMAGE)" -f "$(ROOT)/Dockerfile" "$(ROOT)"

docker-test-elfs: docker-riscv-tests-elfs docker-arch-test-elfs

docker-test docker-firmware docker-fpga-prep docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test:
	mkdir -p "$(DOCKER_BUILD_DIR)/home"
	$(DOCKER) run --rm --platform linux/amd64 --user "$$(id -u):$$(id -g)" $(DOCKER_RUN_ARGS) \
		-v "$(ROOT):/work/kv32" -v "$(DOCKER_BUILD_DIR):/work/kv32/build/docker" \
		-e HOME=/work/kv32/build/docker/home -w /work/kv32 "$(TOOLCHAIN_IMAGE)" \
		make $(patsubst docker-%,%,$@) BUILD_DIR=/work/kv32/build/docker ACT_BUILD_DIR=/work/kv32/build/docker/act \
		SAIL_DIR=/opt/sail \
		CXX=g++ CROSS_COMPILE="$(CROSS_COMPILE)" \
		ACT_MAKE_ARGS='MISE= UV=' ACT_JOBS="$(ACT_JOBS)" EXTENSIONS="$(EXTENSIONS)" \
		RISCV_TESTS_ARGS="$(RISCV_TESTS_ARGS)"
