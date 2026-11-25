# 机器模式中断与 MMIO 平台阶段；构建产物保存在源码目录之外。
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

.PHONY: all help configure lint build test peripheral-test
all: test

help:
	@printf '%s\n' 'make lint：严格 RTL lint，启用断言' 'make build：构建 Verilator 仿真器' 'make test：运行核心、中断、MMIO、UART 集成回归及直接外设测试' 'make peripheral-test：独立验证外设背压、复位和 UART 逐拍波形' '可选 BUILD_DIR=/absolute/external/path，默认新建临时目录' 'A、可综合 RAM、Sail/ACT4 和 FPGA 集成仍待完成；misa 暂只声明 I。'

configure:
	$(PYTHON) "$(ROOT)/tools/configure.py" --build-dir "$(BUILD_DIR)" --verilator "$(VERILATOR)" --cxx "$(CXX)"

lint: configure
	$(VERILATOR) --lint-only $(VFLAGS) $(RTL)

build: configure
	$(VERILATOR) --cc --exe --build $(VFLAGS) -j 2 --Mdir "$(OBJ_DIR)" -MAKEFLAGS "CXX=$(CXX)" -CFLAGS "-std=c++17 -I$(GEN_DIR) -Wall -Wextra" $(RTL) "$(ROOT)/sim/main.cpp" -o kv32_sim
	@printf 'Simulator: %s\n' "$(OBJ_DIR)/kv32_sim"

peripheral-test: configure
	$(VERILATOR) --binary --timing --assert -Wall --top-module kv32_mmio_tb -I$(GEN_DIR) --Mdir "$(BUILD_DIR)/mmio_tb" -MAKEFLAGS "CXX=$(CXX)" $(ROOT)/rtl/kv32_pkg.sv $(ROOT)/rtl/kv32_mmio.sv $(ROOT)/sim/kv32_mmio_tb.sv
	"$(BUILD_DIR)/mmio_tb/Vkv32_mmio_tb"

test: build peripheral-test
	$(PYTHON) "$(ROOT)/tests/run_tests.py" --sim "$(OBJ_DIR)/kv32_sim" --build-dir "$(BUILD_DIR)"
	@printf 'Results: see the per-run JSON path above.\nTools: %s\n' "$(BUILD_DIR)/tool_versions.json"
