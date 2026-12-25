# KV32 M1 bare-metal boot firmware

Spec 3.3 (boot layout / software ABI) and the 10.4 "Boot/software" test row.
Cross-compiled with LLVM (`-march=rv32ia_zicsr -mabi=ilp32`), linked with lld.

## Build and run

```
make firmware          # builds build/firmware/bench/kv32-firmware.elf + image audit
make test              # regression includes firmware_boot / firmware_boot_stalled
```

Requires Homebrew LLVM (`/opt/homebrew/opt/llvm`) and lld on PATH; override
with `LLVM_PREFIX`.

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
compiler flags): ELF flags must be 0 (no compressed/float/RVE/TSO) and the
disassembly must contain no M/C/F/D instructions.
