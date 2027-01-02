# KV32 M2; build products stay out of git.
PYTHON ?= python3
export PYTHONDONTWRITEBYTECODE := 1
VERILATOR ?= verilator
override PIPELINE_VERSION := 2
CONFIGURE_CMD = $(PYTHON) "$(ROOT)/tools/configure.py" --build-dir "$(BUILD_DIR)" --config "$(PLATFORM_CONFIG)" --verilator "$(VERILATOR)" --cxx "$(CXX)" --vflags "$(VFLAGS)"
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
RTL_COMMON := $(addprefix $(ROOT)/rtl/,kv32_pkg.sv kv32_csr.sv kv32_compressed.sv)
RTL_PIPELINE := $(addprefix $(ROOT)/rtl/,kv32_ifu.sv kv32_mem_arbiter.sv kv32_decoder.sv kv32_alu.sv kv32_gpr.sv kv32_exu.sv kv32_lsu.sv kv32_commit.sv)
RTL_PLATFORM := $(addprefix $(ROOT)/rtl/,kv32_core.sv kv32_pma.sv kv32_mmio.sv kv32_platform.sv)
RTL_DESIGN := $(RTL_COMMON) $(RTL_PIPELINE) $(RTL_PLATFORM)
RTL := $(RTL_DESIGN) $(ROOT)/sim/kv32_sim_top.sv
SIM_PARAMETERS ?=
VFLAGS := --assert -Wall --top-module kv32_sim_top -I$(GEN_DIR) $(SIM_PARAMETERS)
# Warnings in Verilator-generated code and runtime headers are outside our control;
# apply strict -Werror checks only to handwritten main.cpp, using -isystem to exclude runtime header warnings.
VERILATOR_ROOT_DIR = $(shell $(VERILATOR) --getenv VERILATOR_ROOT)
MAIN_CHECK_FLAGS = -std=c++17 -fsyntax-only -Wall -Wextra -Werror -I$(GEN_DIR) -I$(OBJ_DIR) -isystem $(VERILATOR_ROOT_DIR)/include -isystem $(VERILATOR_ROOT_DIR)/include/vltstd

.PHONY: all help configure viewer-config lint build test compressed-test peripheral-test ram-test m2-test m2-frontend-test m2-exu-test m2-commit-test m2-lsu-test m2-pipeline-test sail-diff arch-test-elfs arch-test riscv-tests-fetch riscv-tests-elfs riscv-tests firmware syn-check fpga-prep
all: test

help:
	@printf '\n%s\n' 'KV32 build and test tools' 'Usage: make <target> [VARIABLE=value ...]'
	@printf '\n%s\n' 'Docker workflow (recommended)'
	@printf '  %-26s %s\n' \
		'docker-toolchains'       'Initialize dependencies and build the GNU/Sail/ACT4 image' \
		'docker-test'             'Run the full regression with GNU-built firmware' \
		'docker-gate-g'           'Run all Gate G tracks offline in the existing toolchain image' \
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
		'm2-test'                'Test pipeline modules and integrated control races' \
		'review-fix-unit'        'Run lightweight review controls without external tools' \
		'gate-g-unit'            'Run Gate G controls in a fresh BUILD_DIR=build/gate-g-*' \
		'gate-g'                 'Run Gate G and write its ledger in a fresh BUILD_DIR=build/gate-g-*' \
		'review-fix-test'        'Replay review controls, fixed-M1 UART and board simulation/synthesis' \
		'firmware'               'Compile and audit firmware with GNU tools' \
		'firmware-bench'         'Alias for firmware' \
		'riscv-tests'            'Compile and run upstream RV32I/A/C tests' \
		'riscv-tests-elfs'       'Compile upstream RV32I/A/C tests only' \
		'arch-test'              'Compile and run ACT4 architectural tests' \
		'arch-test-elfs'         'Compile ACT4 architectural tests only' \
		'sail-diff'              'Compare an explicit RESULTS_JSON regression against Sail'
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
	@printf '\n%s\n\n' 'Build outputs stay under build/. See docs/tools.md for requirements.'

viewer-config:
	$(PYTHON) "$(ROOT)/tools/configure.py" --viewer --config "$(PLATFORM_CONFIG)"

configure:
	$(CONFIGURE_CMD)

lint: configure
	$(VERILATOR) --lint-only $(VFLAGS) $(RTL)

build: configure
	$(CONFIGURE_CMD) --compile $(VERILATOR) --cc --exe --build $(VFLAGS) -j 2 --Mdir "$(OBJ_DIR)" -MAKEFLAGS "CXX=$(CXX)" -CFLAGS "-std=c++17 -I$(GEN_DIR)" $(RTL) "$(ROOT)/sim/main.cpp" -o kv32_sim \
		--check $(CXX) $(MAIN_CHECK_FLAGS) "$(ROOT)/sim/main.cpp"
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

M2_FRONTEND_SEEDS ?= 1 7 4660 3735928559
M2_TB_FLAGS = --binary --timing --assert -Wall -Wno-UNUSEDPARAM -I$(GEN_DIR) -CFLAGS "-std=c++20" -MAKEFLAGS "CXX=$(CXX)"
M2_FRONTEND_RTL := $(addprefix $(ROOT)/rtl/,kv32_pkg.sv kv32_compressed.sv kv32_ifu.sv kv32_mem_arbiter.sv kv32_pma.sv)
M2_EXU_RTL := $(addprefix $(ROOT)/rtl/,kv32_pkg.sv kv32_decoder.sv kv32_alu.sv kv32_gpr.sv kv32_exu.sv)
M2_COMMIT_RTL := $(addprefix $(ROOT)/rtl/,kv32_pkg.sv kv32_csr.sv kv32_lsu.sv kv32_commit.sv)

m2-frontend-test: configure
	$(VERILATOR) $(M2_TB_FLAGS) --top-module kv32_frontend_tb --Mdir "$(BUILD_DIR)/frontend_tb" $(M2_FRONTEND_RTL) $(ROOT)/sim/kv32_frontend_tb.sv
	@set -e; for seed in $(M2_FRONTEND_SEEDS); do "$(BUILD_DIR)/frontend_tb/Vkv32_frontend_tb" +seed=$$seed; done

m2-exu-test: configure
	$(VERILATOR) $(M2_TB_FLAGS) --top-module kv32_exu_tb --Mdir "$(BUILD_DIR)/exu_tb" $(M2_EXU_RTL) $(ROOT)/sim/kv32_exu_tb.sv
	"$(BUILD_DIR)/exu_tb/Vkv32_exu_tb"

m2-commit-test: configure
	$(VERILATOR) $(M2_TB_FLAGS) --top-module kv32_commit_tb --Mdir "$(BUILD_DIR)/commit_tb" $(M2_COMMIT_RTL) $(ROOT)/sim/kv32_commit_tb.sv
	"$(BUILD_DIR)/commit_tb/Vkv32_commit_tb"

m2-lsu-test: configure
	$(VERILATOR) $(M2_TB_FLAGS) --top-module kv32_lsu_tb --Mdir "$(BUILD_DIR)/lsu_tb" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_lsu.sv $(ROOT)/sim/kv32_lsu_tb.sv
	"$(BUILD_DIR)/lsu_tb/Vkv32_lsu_tb"

m2-pipeline-test: configure
	$(VERILATOR) $(M2_TB_FLAGS) --top-module kv32_pipeline_tb --Mdir "$(BUILD_DIR)/pipeline_tb" $(RTL_DESIGN) $(ROOT)/sim/kv32_pipeline_tb.sv
	"$(BUILD_DIR)/pipeline_tb/Vkv32_pipeline_tb"

m2-test: m2-frontend-test m2-exu-test m2-commit-test m2-lsu-test m2-pipeline-test

# With an explicit existing ELF (e.g. produced in Docker), do not require native GNU tools.
FIRMWARE_OVERRIDE := $(strip $(FIRMWARE_ELF))
FIRMWARE_ELF ?= $(FIRMWARE_OUT)/kv32-firmware.elf
test: build compressed-test peripheral-test ram-test m2-test review-fix-unit $(if $(FIRMWARE_OVERRIDE),,firmware)
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --pipeline-version $(PIPELINE_VERSION) --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)" --firmware-elf "$(abspath $(FIRMWARE_ELF))"
	@printf 'Results: see the per-run JSON path above.\nTools: %s\n' "$(BUILD_DIR)/tool_versions.json"

.PHONY: review-fix-unit review-fix-test gate-g-unit gate-g docker-gate-g
review-fix-unit:
	$(PYTHON) -B "$(ROOT)/tests/run_tests.py" --self-test
	@mkdir -p "$(BUILD_DIR)"
	@set -eu; work=$$(mktemp -d "$(BUILD_DIR)/m1-controls-XXXXXXXX"); \
		$(PYTHON) -B "$(ROOT)/tests/run_m1_m2_diff.py" --self-test --out-dir "$$work/result"
	$(PYTHON) -B "$(ROOT)/tests/run_platform_review.py" --self-test --scratch-dir "$(BUILD_DIR)"
	KV32_UNIT_BUILD_DIR="$(BUILD_DIR)" $(PYTHON) -B -m unittest discover -v -s "$(ROOT)/tests" -p 'test_*.py'

gate-g-unit:
	$(PYTHON) -B "$(ROOT)/tests/run_gate_g.py" unit --build-dir "$(BUILD_DIR)" --make "$(MAKE)"

gate-g:
	$(PYTHON) -B "$(ROOT)/tests/run_gate_g.py" run --build-dir "$(BUILD_DIR)" --make "$(MAKE)" \
		--verilator "$(VERILATOR)" --cxx "$(CXX)" --cross-compile "$(CROSS_COMPILE)" \
		--deps-dir "$(DEPS_DIR)" --sail-dir "$(SAIL_DIR)" --jobs "$(ACT_JOBS)"

docker-gate-g:
	$(PYTHON) -B "$(ROOT)/tests/run_gate_g.py" docker --build-dir "$(BUILD_DIR)" \
		--docker "$(DOCKER)" --image "$(TOOLCHAIN_IMAGE)" --cross-compile "$(CROSS_COMPILE)" --jobs "$(ACT_JOBS)"

REVIEW_BOARD_DIR ?=
review-fix-test: review-fix-unit lint build m2-commit-test m2-lsu-test ram-test
	@set -eu; run=$$(mktemp -d "$(BUILD_DIR)/review-fix-XXXXXXXX"); \
		printf 'Review evidence: %s\n' "$$run"; \
		$(PYTHON) -B "$(ROOT)/tests/run_m1_m2_diff.py" --make-uart-fixtures "$$run/fixtures"; \
		$(PYTHON) -B "$(ROOT)/tests/run_m1_m2_diff.py" --verilator "$(VERILATOR)" --cxx "$(CXX)" \
			--platform "$(PLATFORM_CONFIG)" --m2 "$(OBJ_DIR)/kv32_sim" --manifest "$$run/fixtures/manifest.json" --out-dir "$$run/m1-m2"; \
		board="$(REVIEW_BOARD_DIR)"; \
		if test -z "$$board"; then \
			board="$$run/board"; \
			$(MAKE) docker-fpga-prep DOCKER_RUN_ARGS='--pull=never --network none' DOCKER_BUILD_DIR="$$run/board-docker" FPGA_OUT="$$board"; \
		fi; \
		$(PYTHON) -B "$(ROOT)/tests/run_platform_review.py" --board-dir "$$board" --out "$$run/board-review" --synth --eda-image "$(DOCKER_IMAGE)"

# Consume an explicitly selected, provenance-checked regression, never the newest result on disk.
sail-diff:
	@test -n "$(RESULTS_JSON)" || { printf '%s\n' 'sail-diff requires RESULTS_JSON=/path/to/this-run/results.json' >&2; exit 2; }
	$(PYTHON) "$(ROOT)/tests/run_sail_diff.py" --results "$(abspath $(RESULTS_JSON))" --sail "$(SAIL_DIR)/bin/sail_riscv_sim" --build-dir "$(BUILD_DIR)"

# ---- Bare-metal boot firmware (GNU GCC/binutils) ----
FIRMWARE_OUT ?= $(ROOT)/build/firmware/bench
firmware:
	$(MAKE) -C "$(ROOT)/firmware" CROSS_COMPILE="$(CROSS_COMPILE)" BOARD=0 OUT="$(abspath $(FIRMWARE_OUT))" -B

SYN_OUT ?= $(BUILD_DIR)/syn
DOCKER_IMAGE ?= local/eda-tools:arm64
SYN_BACKEND ?= sv2v
YOSYS ?= yosys
SYN_RTL := $(RTL_DESIGN) $(ROOT)/rtl/kv32_ram.sv
SYN_PASSES := hierarchy -check -top kv32_platform; proc -latches error; opt; check -assert; scc -expect 0; synth -top kv32_platform -flatten -latches error; check -assert; scc -expect 0; select -assert-none t:*latch* t:*LATCH*;
syn-check: configure
	mkdir -p "$(SYN_OUT)"
ifeq ($(SYN_BACKEND),slang)
	@set -e; for t in 0 1; do \
		$(DOCKER) run --rm --pull=never --user "$$(id -u):$$(id -g)" \
			-v "$(ROOT):/work/kv32:ro" -v "$(GEN_DIR):/generated:ro" -v "$(abspath $(SYN_OUT)):/syn" \
			-w /work/kv32 "$(DOCKER_IMAGE)" yosys -Q -p \
			"read_slang --no-proc --std 1800-2017 --single-unit -DSYNTHESIS=1 -I/generated --top kv32_platform -G TRACE_EN=$$t $(patsubst $(ROOT)/%,%,$(SYN_RTL)); write_rtlil /syn/platform-$$t.il" \
			> "$(SYN_OUT)/slang-$$t.log" 2>&1; \
		$(YOSYS) -Q -p 'read_rtlil "$(SYN_OUT)/platform-'$$t'.il"; $(SYN_PASSES) tee -o "$(SYN_OUT)/flat-'$$t'.txt" stat; write_json "$(SYN_OUT)/flat-'$$t'.json"' \
			> "$(SYN_OUT)/flat-$$t.log" 2>&1; \
	done
else ifeq ($(SYN_BACKEND),sv2v)
	sv2v -DSYNTHESIS -I"$(GEN_DIR)" $(SYN_RTL) > "$(SYN_OUT)/kv32.v"
	$(DOCKER) run --rm --user "$$(id -u):$$(id -g)" -v "$(abspath $(SYN_OUT)):/w" "$(DOCKER_IMAGE)" sh -ec 'for t in 0 1; do /opt/eda/yosys/bin/yosys -Q -p "read_verilog /w/kv32.v; chparam -set TRACE_EN $$t kv32_platform; $(SYN_PASSES) tee -o /w/flat-$$t.txt stat; write_json /w/flat-$$t.json" > /w/flat-$$t.log 2>&1; done'
else
	$(error SYN_BACKEND must be sv2v or slang)
endif
	$(PYTHON) -c 'import json, pathlib, sys; root = pathlib.Path(sys.argv[1]); off, on = [json.loads((root / f"flat-{t}.json").read_text())["modules"]["kv32_platform"] for t in (0, 1)]; assert set(off["ports"]["trace"]["bits"]) == {"0"}; assert any(type(b) is int for b in on["ports"]["trace"]["bits"]); assert all(any(type(b) is int for b in m["ports"]["event_valid"]["bits"]) for m in (off, on)); assert len(off["cells"]) < len(on["cells"])' "$(SYN_OUT)"
	@printf 'synthesis check ok (no latches, no combinational loops, trace pruned); reports: %s/flat-{0,1}.txt\n' "$(SYN_OUT)"

FPGA_OUT ?= $(ROOT)/build/fpga/de25_nano
fpga-prep:
	$(PYTHON) "$(ROOT)/fpga/de25_nano/build.py" --prep-only --board --config "$(PLATFORM_CONFIG)" --cross-compile "$(CROSS_COMPILE)" --out "$(abspath $(FPGA_OUT))"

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

ACT_REVISION := 59bd6c22195d387e6036d31d61b3d0d1d6d8803e
ACT_GENERATE = $(MAKE) CONFIG_FILES="$(ACT_CONFIG)/test_config.yaml" WORKDIR="$$work" JOBS="$(ACT_JOBS)" $(if $(EXTENSIONS),EXTENSIONS=$(EXTENSIONS)) $(ACT_MAKE_ARGS)

# ACT's generators write to their source tree. Run them only in a fresh verified archive.
arch-test-elfs arch-test:
	@set -eu; mkdir -p "$(ACT_WORKDIR)"; run=$$(mktemp -d "$(ACT_WORKDIR)/generate-XXXXXXXX"); \
		src=$$run/source; work=$$run; mkdir "$$src"; \
		test "$$(git -C "$(ARCH_TEST_DIR)" rev-parse --show-toplevel)" = "$$(cd "$(ARCH_TEST_DIR)" && pwd -P)"; \
		test "$$(git -C "$(ARCH_TEST_DIR)" rev-parse HEAD)" = "$(ACT_REVISION)"; \
		git -C "$(ARCH_TEST_DIR)" archive --output="$$run/source.tar" "$(ACT_REVISION)"; \
		tar -xf "$$run/source.tar" -C "$$src"; \
		$(PYTHON) "$(ROOT)/tests/run_arch_tests.py" --build-dir "$(ACT_BUILD_DIR)" --act-dir "$$src" --write-act-archive-manifest "$$run/source-manifest.json"; \
		src_real=$$(cd "$$src" && pwd -P); cfg_real=$$(cd "$(ACT_CONFIG)" && pwd -P); \
		real_gcc=$$(PATH="$(ACT_PATH)" command -v "$(CROSS_COMPILE)gcc"); \
		mkdir "$$run/repro-bin" "$$run/repro-tmp"; \
		repro_tmp=$$(cd "$$run/repro-tmp" && pwd -P); \
		printf '%s\n' '#!/bin/sh' \
			'compile=0' \
			'for arg in "$$@"; do case "$$arg" in -o|-o*) compile=1 ;; esac; done' \
			'if [ "$$compile" = 1 ]; then' \
			"  tmp=\$$(mktemp -d \"$$repro_tmp/gcc-XXXXXXXX\") || exit 1" \
			'  trap "rm -rf \"$$tmp\"" EXIT INT TERM' \
			"  \"$$real_gcc\" -fdebug-prefix-map=\"$$src_real=/kv32-act-src\" -Wa,--debug-prefix-map=\"$$src_real=/kv32-act-src\" -fdebug-prefix-map=\"$$cfg_real=/kv32-act-cfg\" -Wa,--debug-prefix-map=\"$$cfg_real=/kv32-act-cfg\" -fdebug-prefix-map=\"\$$tmp=/kv32-act-tmp\" -Wa,--debug-prefix-map=\"\$$tmp=/kv32-act-tmp\" -dumpdir \"\$$tmp/\" -save-temps \"\$$@\"" \
			'  rc=$$?; rm -rf "$$tmp"; exit "$$rc"' \
			'fi' \
			"exec \"$$real_gcc\" \"\$$@\"" \
			> "$$run/repro-bin/$(CROSS_COMPILE)gcc"; \
		chmod +x "$$run/repro-bin/$(CROSS_COMPILE)gcc"; \
		(cd "$$src" && PATH="$$run/repro-bin:$(ACT_PATH)" $(ACT_GENERATE)); \
		printf 'ACT ELF directory: %s/kv32-rv32ia/elfs\n' "$$work"; \
		if test "$@" = arch-test; then \
			$(MAKE) build PLATFORM_CONFIG="$(ACT_CONFIG)/platform.json" BUILD_DIR="$(ACT_BUILD_DIR)"; \
			PATH="$(ACT_PATH)" $(PYTHON) "$(ROOT)/tests/run_arch_tests.py" --pipeline-version $(PIPELINE_VERSION) --sim "$(ACT_BUILD_DIR)/obj/kv32_sim" \
				--elf-dir "$$work/kv32-rv32ia/elfs" --build-dir "$(ACT_BUILD_DIR)" --act-dir "$$src" --act-archive-manifest "$$run/source-manifest.json" \
				--elf-origin generated --elf-build-command "$(subst ",\",$(ACT_GENERATE))" --sail "$(SAIL_DIR)/bin/sail_riscv_sim"; \
		fi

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
	$(PYTHON) "$(ROOT)/tests/run_riscv_tests.py" run --pipeline-version $(PIPELINE_VERSION) --manifest "$(BUILD_DIR)/riscv-tests/manifest.json" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)" $(RISCV_TESTS_ARGS)

TOOLCHAIN_IMAGE ?= kv32-toolchains:local
DOCKER ?= docker
DOCKER_BUILD_ARGS ?=
DOCKER_BUILD_DIR ?= $(ROOT)/build/docker
DOCKER_BUILD_DIR := $(abspath $(DOCKER_BUILD_DIR))
DOCKER_RUN_ARGS ?=
container_path = $(patsubst $(ROOT)/%,/work/kv32/%,$(abspath $(1)))
DOCKER_BUILD_CONTAINER := $(call container_path,$(DOCKER_BUILD_DIR))
DOCKER_FIRMWARE_OUT := $(if $(filter file,$(origin FIRMWARE_OUT)),$(DOCKER_BUILD_DIR)/firmware/bench,$(abspath $(FIRMWARE_OUT)))
DOCKER_FPGA_OUT := $(if $(filter file,$(origin FPGA_OUT)),$(DOCKER_BUILD_DIR)/fpga/de25_nano,$(abspath $(FPGA_OUT)))
# The repository is read-only: create and mount only selected outputs that are not already covered by DOCKER_BUILD_DIR.
DOCKER_EXTRA_OUTPUTS = $(sort $(filter-out $(DOCKER_BUILD_DIR) $(DOCKER_BUILD_DIR)/%,$(DOCKER_FIRMWARE_OUT) $(DOCKER_FPGA_OUT)))

$(foreach output,$(BUILD_DIR) $(ACT_BUILD_DIR) $(ACT_WORKDIR) $(SYN_OUT) $(DOCKER_BUILD_DIR) $(FIRMWARE_OUT) $(FPGA_OUT),$(if $(filter $(ROOT)/build $(ROOT)/build/%,$(abspath $(output))),,$(error Build outputs must be under $(ROOT)/build: $(output))))

.PHONY: docker-toolchains docker-test docker-firmware docker-fpga-prep docker-test-elfs docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test
docker-toolchains: deps-init
	$(DOCKER) build --pull --platform linux/amd64 $(DOCKER_BUILD_ARGS) -t "$(TOOLCHAIN_IMAGE)" -f "$(ROOT)/Dockerfile" "$(ROOT)"

docker-test-elfs: docker-riscv-tests-elfs docker-arch-test-elfs

docker-test docker-firmware docker-fpga-prep docker-riscv-tests-elfs docker-arch-test-elfs docker-riscv-tests docker-arch-test:
	mkdir -p "$(DOCKER_BUILD_DIR)/home" $(foreach out,$(DOCKER_EXTRA_OUTPUTS),"$(out)")
	$(DOCKER) run --rm --platform linux/amd64 --user "$$(id -u):$$(id -g)" $(DOCKER_RUN_ARGS) \
		-v "$(ROOT):/work/kv32:ro" -v "$(DOCKER_BUILD_DIR):$(DOCKER_BUILD_CONTAINER)" \
		$(foreach out,$(DOCKER_EXTRA_OUTPUTS),-v "$(out):$(call container_path,$(out))") \
		-e HOME="$(DOCKER_BUILD_CONTAINER)/home" -w /work/kv32 "$(TOOLCHAIN_IMAGE)" \
		make $(patsubst docker-%,%,$@) BUILD_DIR=$(DOCKER_BUILD_CONTAINER) ACT_BUILD_DIR=$(DOCKER_BUILD_CONTAINER)/act \
		SAIL_DIR=/opt/sail PLATFORM_CONFIG="$(call container_path,$(PLATFORM_CONFIG))" \
		CXX=g++ CROSS_COMPILE="$(CROSS_COMPILE)" \
		ACT_MAKE_ARGS='MISE= UV=' ACT_JOBS="$(ACT_JOBS)" EXTENSIONS="$(EXTENSIONS)" \
		RISCV_TESTS_ARGS="$(RISCV_TESTS_ARGS)" \
		FIRMWARE_OUT="$(call container_path,$(DOCKER_FIRMWARE_OUT))" \
		$(if $(FIRMWARE_OVERRIDE),FIRMWARE_ELF="$(call container_path,$(FIRMWARE_OVERRIDE))") \
		FPGA_OUT="$(call container_path,$(DOCKER_FPGA_OUT))"
