# RV32IA execution milestone; build products stay outside the source tree.
PYTHON ?= python3
VERILATOR ?= verilator
CXX := clang++
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
ifndef BUILD_DIR
BUILD_DIR := $(shell $(PYTHON) -c "import tempfile; print(tempfile.mkdtemp(prefix='kv32-build-'))")
endif
BUILD_DIR := $(abspath $(BUILD_DIR))
GEN_DIR := $(BUILD_DIR)/generated
OBJ_DIR := $(BUILD_DIR)/obj
RTL := $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_csr.sv $(ROOT)/rtl/kv32_core.sv $(ROOT)/rtl/kv32_pma.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/rtl/kv32_platform.sv $(ROOT)/sim/kv32_sim_top.sv
VFLAGS := --assert -Wall --top-module kv32_sim_top -I$(GEN_DIR)

.PHONY: all help configure viewer-config lint build test peripheral-test
all: test

help:
	@printf '%s\n' 'make viewer-config: refresh the in-tree RTL viewer header (Python only)' 'make lint: strict RTL lint with assertions' 'make build: build the Verilator simulator' 'make test: run RV32IA, CSR, interrupt, MMIO and UART regressions' 'make peripheral-test: direct peripheral backpressure, reset and UART waveform tests' 'Optional BUILD_DIR=/absolute/external/path; default is a fresh temporary directory' 'misa advertises I+A. Synthesizable RAM, synthesis validation, Sail/ACT4 and FPGA integration remain pending.'

viewer-config:
	$(PYTHON) "$(ROOT)/tools/configure.py" --viewer

configure:
	$(PYTHON) "$(ROOT)/tools/configure.py" --build-dir "$(BUILD_DIR)" --verilator "$(VERILATOR)" --cxx "$(CXX)"

lint: configure
	$(VERILATOR) --lint-only $(VFLAGS) $(RTL)

build: configure
	$(VERILATOR) --cc --exe --build $(VFLAGS) -j 2 --Mdir "$(OBJ_DIR)" -MAKEFLAGS "CXX=$(CXX)" -CFLAGS "-std=c++17 -I$(GEN_DIR) -Wall -Wextra" $(RTL) "$(ROOT)/sim/main.cpp" -o kv32_sim
	@printf 'Simulator: %s\n' "$(OBJ_DIR)/kv32_sim"

peripheral-test: configure
	$(VERILATOR) --binary --timing --assert -Wall --top-module kv32_mmio_tb -I$(GEN_DIR) --Mdir "$(BUILD_DIR)/mmio_tb" -CFLAGS "-std=c++20" -MAKEFLAGS "CXX=$(CXX)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/sim/kv32_mmio_tb.sv
	"$(BUILD_DIR)/mmio_tb/Vkv32_mmio_tb"

test: build peripheral-test
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)"
	@printf 'Results: see the per-run JSON path above.\nTools: %s\n' "$(BUILD_DIR)/tool_versions.json"
