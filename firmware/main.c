// SPDX-License-Identifier: Apache-2.0
// KV32 M1 bare-metal demo firmware (spec 3.3, 10.4 "Boot/software").
// Exercises: startup/BSS/stack/gp, UART text, ECALL trap handling, timer and
// software interrupts, externally driven interrupt (bench irq window), and a
// constrained LR/SC atomic loop in RAM. Reports 0 to tohost on success.

#include <stdint.h>

#define UART_TX      (*(volatile uint32_t *)0x10000000u)
#define UART_STATUS  (*(volatile uint32_t *)0x10000004u)
#define MSIP         (*(volatile uint32_t *)0x02000000u)
#define MTIMECMP_LO  (*(volatile uint32_t *)0x02004000u)
#define MTIMECMP_HI  (*(volatile uint32_t *)0x02004004u)
#define MTIME_LO     (*(volatile uint32_t *)0x0200BFF8u)
#define MTIME_HI     (*(volatile uint32_t *)0x0200BFFCu)

#define CSR_READ(name) ({ uint32_t v; __asm__ volatile("csrr %0, " #name : "=r"(v)); v; })
#define CSR_WRITE(name, v) __asm__ volatile("csrw " #name ", %0" :: "r"(v))
#define CSR_SET(name, v) __asm__ volatile("csrs " #name ", %0" :: "r"(v))
#define CSR_CLEAR(name, v) __asm__ volatile("csrc " #name ", %0" :: "r"(v))

// BSS must arrive zeroed by startup, .data with its initialized value.
static uint32_t bss_probe[64];
static uint32_t data_probe = 0xC0DE5678u;
static volatile uint32_t atomic_cell = 0;

static volatile uint32_t ecall_seen;
static volatile uint32_t timer_seen;
static volatile uint32_t soft_seen;
#ifndef KV32_NO_EXT_IRQ
static volatile uint32_t ext_seen;
#endif

static void uart_putc(char c) {
    while (!(UART_STATUS & 1u)) { }
    UART_TX = (uint32_t)(uint8_t)c;
}

static void uart_puts(const char *s) {
    while (*s) uart_putc(*s++);
}

static void uart_puthex(uint32_t v) {
    static const char hex[] = "0123456789abcdef";
    uart_puts("0x");
    for (int i = 28; i >= 0; i -= 4) uart_putc(hex[(v >> i) & 15u]);
}

// Trap handler: advance mepc past ECALL, record interrupt causes, clear the
// corresponding source, return with MRET. Synchronous faults other than ECALL
// are fatal (report the cause through tohost).
//
// Written as a naked function: a normal C prologue would clobber the caller's
// stack frame, and MRET must restore the exact interrupted context. Only
// caller-saved temporaries (t0-t2) are used; handler state lives in globals.
__attribute__((naked)) void kv32_trap_handler(void) {
    __asm__ volatile(
        "csrr  t0, mcause\n"
        "li    t1, 11\n"
        "beq   t0, t1, .Lecall\n"
        "li    t1, 0x80000007\n"
        "beq   t0, t1, .Ltimer\n"
        "li    t1, 0x80000003\n"
        "beq   t0, t1, .Lsoft\n"
        "li    t1, 0x8000000B\n"
        "beq   t0, t1, .Lext\n"
        // Unexpected fault: tohost = 0x100 | cause.
        "li    t1, 0x100\n"
        "or    t0, t0, t1\n"
        "li    t1, 0x80001000\n"
        "sw    t0, 0(t1)\n"
        ".Lfatal: j .Lfatal\n"
        ".Lecall:\n"
        "csrr  t0, mepc\n"
        "addi  t0, t0, 4\n"
        "csrw  mepc, t0\n"
        "la    t1, ecall_seen\n"
        "lw    t0, 0(t1)\n"
        "addi  t0, t0, 1\n"
        "sw    t0, 0(t1)\n"
        "mret\n"
        ".Ltimer:\n"
        "li    t1, 0x02004000\n"
        "li    t0, -1\n"
        "sw    t0, 0(t1)\n"
        "sw    t0, 4(t1)\n"
        "la    t1, timer_seen\n"
        "lw    t0, 0(t1)\n"
        "addi  t0, t0, 1\n"
        "sw    t0, 0(t1)\n"
        "mret\n"
        ".Lsoft:\n"
        "li    t1, 0x02000000\n"
        "sw    zero, 0(t1)\n"
        "la    t1, soft_seen\n"
        "lw    t0, 0(t1)\n"
        "addi  t0, t0, 1\n"
        "sw    t0, 0(t1)\n"
        "mret\n"
        ".Lext:\n"
#ifdef KV32_NO_EXT_IRQ
        "mret\n"
#else
        "la    t1, ext_seen\n"
        "lw    t0, 0(t1)\n"
        "addi  t0, t0, 1\n"
        "sw    t0, 0(t1)\n"
        "li    t0, 0x800\n"
        "csrc  mie, t0\n"
        "mret\n"
#endif
        );
}

// Constrained LR/SC loop (spec 9.5): add `delta` to *cell atomically and
// return the observed old value. Between LR and SC only the add and the
// branch-back are allowed; keep the loop within the constrained form.
static uint32_t atomic_add(volatile uint32_t *cell, uint32_t delta) {
    uint32_t old, tmp, failed;
    __asm__ volatile(
        "1: lr.w   %[old], (%[cell])\n"
        "   add    %[tmp], %[old], %[delta]\n"
        "   sc.w   %[failed], %[tmp], (%[cell])\n"
        "   bnez   %[failed], 1b\n"
        : [old] "=&r"(old), [tmp] "=&r"(tmp), [failed] "=&r"(failed)
        : [cell] "r"(cell), [delta] "r"(delta)
        : "memory");
    return old;
}

static uint64_t mtime_read(void) {
    uint32_t hi, lo, hi2;
    do {
        hi = MTIME_HI;
        lo = MTIME_LO;
        hi2 = MTIME_HI;
    } while (hi != hi2);
    return ((uint64_t)hi << 32) | lo;
}

int main(void) {
    uart_puts("KV32 M1 firmware\n");

    // 1. BSS/stack/gp sanity: BSS zeroed, .data initialized, stack writable.
    for (unsigned i = 0; i < 64; i++) {
        if (bss_probe[i] != 0) return 10;
    }
    if (data_probe != 0xC0DE5678u) return 11;
    volatile uint32_t stack_probe = 0x1234u;
    if (stack_probe != 0x1234u) return 12;
    bss_probe[7] = 0xA5A5u;
    if (bss_probe[7] != 0xA5A5u) return 13;
    uart_puts("bss/stack ok\n");

    // 2. ECALL trap round-trip.
    __asm__ volatile("ecall");
    if (ecall_seen != 1) return 20;
    uart_puts("ecall ok\n");

    // 3. RAM atomic loop: 100 increments of 3 through LR/SC.
    for (unsigned i = 0; i < 100; i++) {
        uint32_t old = atomic_add(&atomic_cell, 3);
        if (old != 3u * i) return 30;
    }
    if (atomic_cell != 300u) return 31;
    uart_puts("atomic ok: ");
    uart_puthex(atomic_cell);
    uart_putc('\n');

    // 4. Software interrupt via MMIO msip.
    CSR_SET(mie, 0x8u);
    CSR_SET(mstatus, 0x8u);
    MSIP = 1;
    for (unsigned spin = 0; spin < 100000u && !soft_seen; spin++) { }
    if (soft_seen != 1) return 40;
    uart_puts("soft irq ok\n");

    // 5. Timer interrupt: arm mtimecmp a short distance ahead.
    uint64_t now = mtime_read();
    uint64_t target = now + 2000u;
    MTIMECMP_LO = 0xFFFFFFFFu;
    MTIMECMP_HI = (uint32_t)(target >> 32);
    MTIMECMP_LO = (uint32_t)target;
    CSR_SET(mie, 0x80u);
    for (unsigned spin = 0; spin < 1000000u && !timer_seen; spin++) { }
    if (timer_seen != 1) return 50;
    CSR_CLEAR(mie, 0x80u);
    uart_puts("timer irq ok\n");

    // 6. External interrupt: the bench drives irq_meip in a fixed cycle window
    //    (see tests/run_tests.py firmware case). Wait for it with MEIE enabled.
    //    Define KV32_NO_EXT_IRQ for boards without an external interrupt source;
    //    the step is then skipped and reported as such.
#ifdef KV32_NO_EXT_IRQ
    uart_puts("ext irq skipped (no board source)\n");
#else
    CSR_SET(mie, 0x800u);
    for (unsigned spin = 0; spin < 4000000u && !ext_seen; spin++) { }
    if (ext_seen != 1) return 60;
    CSR_CLEAR(mstatus, 0x8u);
    uart_puts("ext irq ok\n");
#endif

    uart_puts("PASS\n");
    // Let the final UART frame finish before reporting tohost: the bench stops
    // at the tohost store, which would otherwise cut the last frame short.
    while (!(UART_STATUS & 1u)) { }
    return 0;
}
