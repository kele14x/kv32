# KV32 bare-metal boot firmware

The default [M2 core](../docs/kv32-m2-design-spec.md) inherits the boot ABI from [M1 §3.3](../docs/kv32-m1-design-spec.md): reset initializes `sp` to the 16-byte-aligned RAM limit (`0x80020000` on the default platform).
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
+0x1040. The stack grows down through the last 8 KiB of RAM
(`[0x8001e000, 0x80020000)`); the ELF does not load that range. The linker keeps
text below tohost and allocated sections below the stack reserve.

## Image audit

`make firmware` audits the linked image (spec 3.3: audit the image, not only
compiler flags): ELF flags must be 0 or 1 (RVC allowed; no float/RVE/TSO),
and the disassembly must contain no M/F/D instructions. The audit also checks
stack bounds and the reset instructions that initialize `sp`. Run
`make -C firmware test-stack` with the same GNU toolchain to verify that static
data ending at the stack bottom links and that a one-byte overlap is rejected.
