# SPDX-License-Identifier: Apache-2.0
CROSS_COMPILE ?= riscv32-unknown-elf-
CC := $(CROSS_COMPILE)gcc
OBJDUMP := $(CROSS_COMPILE)objdump
READELF := $(CROSS_COMPILE)readelf
TARGET := -march=rv32iac_zicsr -mabi=ilp32
CFLAGS := $(TARGET) -O2 -ffreestanding -fno-builtin -nostdlib -Wall -Wextra -Werror \
          -mno-relax -msmall-data-limit=0 -fno-pie
LDFLAGS := $(TARGET) -nostdlib -nostartfiles -static -no-pie -Wl,--no-relax \
           -Wl,-T,link.ld -Wl,--build-id=none -Wl,-z,noexecstack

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

.PHONY: all clean audit test-stack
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
# No floating-point or M instructions may appear in the disassembly.
audit: $(OUT)/kv32-firmware.elf
	@$(READELF) -h $< | grep -Eq 'Flags:.*0x[01],' || { echo "AUDIT FAIL: ELF flags"; exit 1; }
	@if $(OBJDUMP) -d $< | grep -E '\t(f[a-z]+\.|mul|div|rem)' | grep -v '^\s*[0-9a-f]+ <'; then \
		echo "AUDIT FAIL: unsupported instruction in image"; exit 1; fi
	@LC_ALL=C $(READELF) -Ws "$<" | awk '\
		$$8 == "__stack_top"    { top = $$2 } \
		$$8 == "__stack_bottom" { bottom = $$2 } \
		$$8 == "__bss_end"      { bss = $$2 } \
		END { exit !(top == "80020000" && bottom == "8001e000" && \
		             length(bss) == 8 && "x" bss <= "x" bottom) }' || \
		{ echo "AUDIT FAIL: stack bounds or static data overlap"; exit 1; }
	@# With relaxation off, la sp at reset must be AUIPC sp,0x20; ADDI sp,sp,0.
	@LC_ALL=C $(OBJDUMP) -d -j .text.init "$<" | awk '\
		$$1 == "80000000:" { top = $$2 } \
		$$1 == "80000004:" { low = $$2 } \
		END { exit !(top == "00020117" && low == "00010113") }' || \
		{ echo "AUDIT FAIL: reset does not initialize sp to 0x80020000"; exit 1; }
	@echo "audit ok: rv32iac_zicsr image, no M/F/D instructions, initial sp 0x80020000 with 8 KiB reserve"

# The two fixtures differ by one BSS byte: exact fit must link; overlap must not.
test-stack: $(OUT)/start.o
	@set -e; for overflow in 0 1; do \
		printf '%s\n' '.text' '.globl main, kv32_trap_handler' 'main: ret' \
			'kv32_trap_handler: mret' '.bss' '.space 0x1e000 - 0x1040 + overflow' | \
			$(CC) $(TARGET) -Wa,--defsym,overflow=$$overflow -x assembler -c - \
			-o "$(OUT)/stack-$$overflow.o"; \
	done
	$(CC) $(LDFLAGS) "$<" "$(OUT)/stack-0.o" -o "$(OUT)/stack-fit.elf"
	@LC_ALL=C $(READELF) -Ws "$(OUT)/stack-fit.elf" | \
		awk '$$8 == "__bss_end" && $$2 == "8001e000" { fit = 1 } END { exit !fit }'
	@if LC_ALL=C $(CC) $(LDFLAGS) "$<" "$(OUT)/stack-1.o" \
		-o "$(OUT)/stack-overlap.elf" > "$(OUT)/stack-overlap.log" 2>&1; then \
		echo "TEST FAIL: overlapping static data linked"; exit 1; fi
	@grep -F 'firmware static data overlaps the stack reserve' "$(OUT)/stack-overlap.log"
	@echo "test-stack ok: exact fit links; one-byte overlap is rejected"

clean:
	@echo "remove $(OUT) manually if desired (no destructive clean target)"
