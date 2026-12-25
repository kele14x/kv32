# SPDX-License-Identifier: Apache-2.0
# KV32 M1 bare-metal firmware. Requires LLVM with the RISC-V target and lld
# (Homebrew: /opt/homebrew/opt/llvm/bin, /opt/homebrew/bin/ld.lld).
LLVM_PREFIX ?= /opt/homebrew/opt/llvm
CC := $(LLVM_PREFIX)/bin/clang
OBJDUMP := $(LLVM_PREFIX)/bin/llvm-objdump
READELF := $(LLVM_PREFIX)/bin/llvm-readelf
TARGET := --target=riscv32 -march=rv32ia_zicsr -mabi=ilp32
CFLAGS := $(TARGET) -O2 -ffreestanding -fno-builtin -nostdlib -Wall -Wextra -Werror \
          -mno-relax -msmall-data-limit=0
LDFLAGS := $(TARGET) -nostdlib -fuse-ld=lld -Wl,-T,link.ld -Wl,--build-id=none \
           -Wl,-z,noexecstack

ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/..)
# Board variant: no external interrupt source on the DE25-Nano wiring.
BOARD ?= 0
OUT ?= $(ROOT)/build/firmware/$(if $(filter 1,$(BOARD)),board,bench)
OUT := $(abspath $(OUT))
ifeq ($(filter $(ROOT)/build $(ROOT)/build/%,$(OUT)),)
$(error OUT must be under $(ROOT)/build)
endif
ifeq ($(BOARD),1)
CFLAGS_EXTRA := -DKV32_NO_EXT_IRQ
endif

.PHONY: all clean audit
all: $(OUT)/kv32-firmware.elf audit

$(OUT):
	mkdir -p $(OUT)

$(OUT)/start.o: start.S | $(OUT)
	$(CC) $(TARGET) -c start.S -o $@

$(OUT)/main.o: main.c | $(OUT)
	$(CC) $(CFLAGS) $(CFLAGS_EXTRA) -c main.c -o $@

$(OUT)/kv32-firmware.elf: $(OUT)/start.o $(OUT)/main.o link.ld
	$(CC) $(LDFLAGS) $(OUT)/start.o $(OUT)/main.o -o $@
	$(OBJDUMP) -d $@ > $(OUT)/kv32-firmware.dis

# Image audit (spec 3.3: audit the linked image, not only compiler flags):
# no compressed/float/M instructions may appear in the disassembly.
audit: $(OUT)/kv32-firmware.elf
	@$(READELF) -h $< | grep -Eq 'Flags:.*0x0' || { echo "AUDIT FAIL: ELF flags"; exit 1; }
	@if $(OBJDUMP) -d $< | grep -E '\t(c\.|f[a-z]+\.|mul|div|rem)' | grep -v '^\s*[0-9a-f]+ <'; then \
		echo "AUDIT FAIL: unsupported instruction in image"; exit 1; fi
	@echo "audit ok: rv32ia_zicsr image, no M/C/F/D instructions"

clean:
	@echo "remove $(OUT) manually if desired (no destructive clean target)"
