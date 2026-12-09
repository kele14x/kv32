// SPDX-License-Identifier: Apache-2.0
// RVMODEL macros for KV32 M1 running in sim/main.cpp (kv32_sim).
//
// Testbench words live in the top 256 bytes of the 16 MiB ACT RAM, outside the
// linker's RAM region (link.ld), so they never collide with test data:
//   KV32_TOHOST    - kv32_sim --tohost: 1 = pass, other nonzero = fail.
//   KV32_IRQ_CTRL  - kv32_sim --irq-ctrl: bit 0 of the last stored word drives irq_meip.
// Platform registers are the KV32 MMIO map (spec 8.2, 8.3).

#ifndef _RVMODEL_MACROS_H
#define _RVMODEL_MACROS_H

#define KV32_TOHOST    0x80FFFF00
#define KV32_IRQ_CTRL  0x80FFFF04
#define KV32_UART_TX   0x10000000

#define RVMODEL_DATA_SECTION

#define STANDARD_SM_SUPPORTED

// Unmapped in both KV32 (PMA denies every access kind) and the Sail memory map.
#define RVMODEL_ACCESS_FAULT_ADDRESS 0x20000000

##### TERMINATION #####

#define RVMODEL_HALT_PASS  \
  li t0, KV32_TOHOST      ;\
  li t1, 1                ;\
  sw t1, 0(t0)            ;\
  self_loop_pass:         ;\
    j self_loop_pass      ;

#define RVMODEL_HALT_FAIL  \
  li t0, KV32_TOHOST      ;\
  li t1, 3                ;\
  sw t1, 0(t0)            ;\
  self_loop_fail:         ;\
    j self_loop_fail      ;

##### IO #####

// TXDATA accepts SB at its exact address and back-pressures while busy, so no
// STATUS polling is needed.
#define RVMODEL_IO_WRITE_STR(_R1, _R2, _R3, _STR_PTR) \
1:                           ;                        \
  lbu  _R1, 0(_STR_PTR)      ; /* Load byte */        \
  beqz _R1, 3f               ; /* Exit if null */     \
  li   _R2, KV32_UART_TX     ;                        \
  sb   _R1, 0(_R2)           ;                        \
  addi _STR_PTR, _STR_PTR, 1 ; /* Next char */        \
  j 1b                       ; /* Loop */             \
3:

##### Interrupt Latency #####

// Interrupts are recognized at the next instruction boundary.
#define RVMODEL_INTERRUPT_LATENCY 10

##### Machine Timer #####

// mtime advances once per clock; KV32 needs several clocks per instruction.
#define RVMODEL_TIMER_INT_SOON_DELAY 10000

#define RVMODEL_MTIME_ADDRESS     0x0200BFF8
#define RVMODEL_MTIMECMP_ADDRESS  0x02004000
#define RVMODEL_MSIP_ADDRESS      0x02000000

##### Machine Interrupts #####

#define RVMODEL_SET_MEXT_INT(_R1, _R2)  \
    li _R1, KV32_IRQ_CTRL          ;    \
    li _R2, 1                      ;    \
    sw _R2, 0(_R1)

#define RVMODEL_CLR_MEXT_INT(_R1, _R2)  \
    li _R1, KV32_IRQ_CTRL          ;    \
    sw zero, 0(_R1)

#define RVMODEL_SET_MSW_INT(_R1, _R2)   \
    li _R1, RVMODEL_MSIP_ADDRESS   ;    \
    li _R2, 1                      ;    \
    sw _R2, 0(_R1)

#define RVMODEL_CLR_MSW_INT(_R1, _R2)   \
    li _R1, RVMODEL_MSIP_ADDRESS   ;    \
    sw zero, 0(_R1)

#endif // _RVMODEL_MACROS_H
