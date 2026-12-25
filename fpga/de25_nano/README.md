# KV32 on Terasic DE25-Nano (Gate F preparation)

Target: Terasic DE25-Nano, Altera Agilex 5 SoC FPGA **A5EB013BB23B**,
Quartus Prime **Pro 25.1+** (Agilex 5 requires Pro; macOS is not supported
by Quartus — build on Linux/Windows).

## Files

| File | Purpose |
|---|---|
| `kv32_de25_top.sv` | Board top: reset synchronizer (KEY[0]), platform (TRACE_EN=0), synthesizable RAM, status LEDs |
| `kv32_de25.qsf` | Device, source list, pin assignments (Terasic user manual rev B) |
| `kv32_de25.sdc` | 50 MHz clock, false paths on async keys / slow outputs |
| `build.py` | Generates config header (UART_DIV=434 ≈ 115200 baud @ 50 MHz) + `firmware.hex`, then runs Quartus |
| `../../build/fpga/de25_nano/` | Prepared project, generated inputs, firmware and Quartus outputs |

Board I/O:
- `CLOCK1_50` PIN_V16 (50 MHz)
- `KEY[0]` PIN_C8 = reset (active-low, synchronized, ≥4 clocks)
- `LEDR[0]` heartbeat, `LEDR[1]` firmware PASS, `LEDR[2]` firmware FAIL (active-low)
- `UART_TX` → GPIO header pin **PIN_AF12 (placeholder — verify against the
  board schematic / your wiring before first programming and edit the .qsf)**.
  Connect a 3.3 V USB-UART adapter; firmware output is 115200 8N1.

The external interrupt input is tied low on-board. `make fpga-prep` builds
the **board firmware variant** (`KV32_NO_EXT_IRQ`): step 6 prints
"ext irq skipped (no board source)" instead of waiting. The bench regression
always builds the full variant with the MEIP window.

## Build

On this machine (prep only):
```
make docker-toolchains
make docker-fpga-prep   # GNU firmware + generated config + firmware.hex
make syn-check          # host sv2v + separate Yosys Docker image
```

Docker preparation uses the image's GNU cross toolchain. Native `make fpga-prep`
needs GNU GCC/binutils on PATH (`CROSS_COMPILE` selects the prefix).
Preparation writes only to the git-ignored `build/fpga/de25_nano/` directory;
board firmware is separate from the bench firmware used by `make test`.
On a Quartus machine, copy the repo including `build/fpga/de25_nano/`:
```
cd build/fpga/de25_nano
quartus_sh --flow compile kv32_de25
quartus_pgm -c "DE25-Nano [USB-1]" -m jtag -o "p;output_files/kv32_de25.sof"
```

Expected board behavior after programming: heartbeat on LEDR[0]; firmware
runs from M20K-initialized RAM; UART prints the demo transcript ending in
"ext irq skipped (no board source)" + PASS; LEDR[1] lights on PASS.

## Generic synthesis evidence (yosys 0.69 via sv2v, 2026-12-09)

`make syn-check` (no latch inference, `check -assert` clean):

| Config | Cells (generic) | Flip-flops |
|---|---:|---:|
| kv32_platform TRACE_EN=1 | 16,023 | 2,803 |
| kv32_platform TRACE_EN=0 | 15,494 | 2,100 |

TRACE_EN=0 removes ~700 FFs of trace payload (verified pruning).

DE25 top (`kv32_de25_top`, TRACE_EN=0, 128 KiB RAM): with `memory -nomap`
the RAM stays a 1 Mbit memory with byte-enable write ports + registered
read (M20K-inferable; ~64 M20K blocks at 512×32). Remaining design: ~108
FFs outside memories in the hierarchical stat plus core GPR file (2×32×32
read ports → kept as registers; see spec-review note on GPR reset cost).

These are generic-library numbers for sanity only; authoritative resource
and timing reports must come from Quartus on the target device.

## Limitations / remaining for Gate F

- Quartus compile, place & route, timing closure at 50 MHz: **not run**
  (no Quartus on this machine). Pin for UART_TX is a placeholder.
- Board bring-up, firmware demo on hardware, resource/timing reports:
  pending hardware access.
- GPR file is fully reset (spec choice) → register implementation, not
  M20K; ~1024 FFs. Acceptable on Agilex 5; revisit only if resources demand.
