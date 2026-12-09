# SPDX-License-Identifier: Apache-2.0
# KV32 M1 reset entry: set sp/gp, clear BSS, enter main (spec 3.3).
# RAM is preinitialized by the loader; only BSS is cleared at runtime.

.section .text.init, "ax"
.globl _reset
_reset:
    la   sp, __stack_top
    la   gp, __global_pointer$
    la   t0, __bss_start
    la   t1, __bss_end
1:  bgeu t0, t1, 2f
    sw   zero, 0(t0)
    addi t0, t0, 4
    j    1b
2:  call main
    # main returns a status: 0 = pass, nonzero = fail code.
    li   t0, 0x80001000        # tohost word (default platform config)
    beqz a0, 3f
    mv   a0, a0                # keep fail code
    j    4f
3:  li   a0, 1
4:  sw   a0, 0(t0)
5:  j    5b

.section .text.trap, "ax"
.globl _trap_entry
_trap_entry:
    j    kv32_trap_handler
