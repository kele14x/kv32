# KV32 bare-metal boot firmware

The default [M2 core](../KV32-M2-Design-Spec.md) inherits the boot ABI from [M1 §3.3](../KV32-M1-Design-Spec.md). The current `link.ld` places a 16-byte-aligned 8 KiB stack above BSS, not at the RAM limit required by that ABI. This is a tracked discrepancy, not evidence of a stack overflow. See the [Gate G task](../KV32-M2-Gate-G-Closure-Task.md).
Cross-compiled with GNU GCC (`-march=rv32iac_zicsr -mabi=ilp32`), linked with GNU ld.

## Build and run

```sh
make docker-toolchains
make docker-firmware   # defaults to build/docker/firmware/bench/kv32-firmware.elf + audit
make docker-test       # regression includes firmware_boot / firmware_boot_stalled
```

The Docker image provides `riscv32-unknown-elf-gcc` and GNU binutils.
Native `make firmware` / `make test` requires a host GNU cross toolchain;
override its prefix with `CROSS_COMPILE`.

## What it exercises

- Startup: `sp` at a 16-byte-aligned stack top, `gp`, runtime BSS clear, `.data`
  initialized by the loader (RAM is preinitialized; no ROM loader).
- UART text output with STATUS polling (spec 8.3).
- ECALL trap round-trip through the M-mode handler (naked handler, MRET).
- Constrained LR/SC loop in RAM: 100 atomic increments (spec 9.5).
- Software interrupt via MMIO `msip`, timer interrupt via the safe
  `mtimecmp` update sequence, external interrupt driven by the bench MEIP
  window (`--irq-start/--irq-end`).
- Success reports 1 to the tohost word (0x80001000); failures report a code.
  The final UART frame is drained before the tohost store so the bench never
  cuts a frame short.

## Memory map (link.ld)

Reset entry at RAM base, trap entry at +0x100, text/rodata below +0x1000
(the tohost word reserved by the default platform config), data/bss from
+0x1040, 8 KiB stack. Linker asserts keep text below tohost and everything
inside RAM.

## Image audit

`make firmware` audits the linked image (spec 3.3: audit the image, not only
compiler flags): ELF flags must be 0 or 1 (RVC allowed; no float/RVE/TSO),
and the disassembly must contain no M/F/D instructions.
