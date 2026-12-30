/* SPDX-License-Identifier: Apache-2.0
 * KV32 M1 bare-metal firmware memory map (spec 3.3).
 * RAM: 128 KiB at 0x80000000 (default platform.json).
 *   [0x0000,0x0100) reset entry      [0x0100,0x0200) trap entry
 *   [0x0200,0x1000) .text/.rodata    0x1000: tohost word (bench convention,
 *   reserved by the default platform config; firmware must not place anything
 *   there)                         [0x1040,...) .data/.bss
 *   [0x1e000,0x20000) downward-growing stack (not loaded from the ELF).
 */
RAM_ORIGIN = 0x80000000;
RAM_LENGTH = 0x00020000;
__stack_top = (RAM_ORIGIN + RAM_LENGTH) & ~0xF;
__stack_bottom = __stack_top - 0x2000;

OUTPUT_ARCH("riscv")
ENTRY(_reset)

MEMORY
{
  /* Only the part below the stack is available to allocated sections. */
  ram (rwx) : ORIGIN = RAM_ORIGIN, LENGTH = __stack_bottom - RAM_ORIGIN
}

SECTIONS
{
  .text.init RAM_ORIGIN : { *(.text.init) } > ram
  . = RAM_ORIGIN + 0x100;
  .text.trap . : { *(.text.trap) } > ram

  . = RAM_ORIGIN + 0x200;
  .text . : { *(.text) *(.text.*) } > ram
  .rodata . : { *(.rodata) *(.rodata.*) *(.srodata) *(.srodata.*) } > ram
  ASSERT(. <= RAM_ORIGIN + 0x1000, "firmware text/rodata must stay below the tohost word")

  . = RAM_ORIGIN + 0x1040;
  PROVIDE(__global_pointer$ = . + 0x800);
  .data . : { *(.data) *(.data.*) *(.sdata) *(.sdata.*) } > ram

  . = ALIGN(16);
  .bss . : {
    __bss_start = .;
    *(.sbss) *(.sbss.*) *(.bss) *(.bss.*) *(COMMON)
    . = ALIGN(16);
    __bss_end = .;
  } > ram

  ASSERT(__bss_end <= __stack_bottom, "firmware static data overlaps the stack reserve")
}
