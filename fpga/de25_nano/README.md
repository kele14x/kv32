# KV32 M2 on Terasic DE25-Nano (Gate H preparation)

**Gate H formal closure is still marked BLOCKED in preparation provenance and
review automation.** Pin and I/O-standard assignments below now follow the
Terasic DE25-Nano User Manual rev B, and local Quartus Prime Pro 26.3.1
compile/timing and LED bring-up passed; external UART capture, standalone flash
boot, and formal Gate H evidence review remain pending.

The target is the Agilex 5 **A5EB013BB23BE4SR1** with Quartus Prime Pro on
Linux/Windows. Preparation and generic simulation/synthesis may run without
Quartus. Neither validates I/O electrical compatibility or physical timing.

## Verified board I/O (manual rev B)

| Signal | FPGA pin | Header / board | I/O standard |
|---|---|---|---|
| `CLOCK1_50` | `PIN_V16` | 50 MHz oscillator | 3.3-V LVCMOS |
| `KEY[0]` / `KEY[1]` | `PIN_C8` / `PIN_C11` | push-buttons, active-low | 3.3-V LVCMOS |
| `LEDR[0]` | `PIN_DF35` | LED[0], active-low | 1.1 V |
| `LEDR[1]` | `PIN_DJ32` | LED[1], PASS | 1.1 V |
| `LEDR[2]` | `PIN_DN22` | LED[2], FAIL | 1.1 V |
| `LEDR[3..7]` | `PIN_DP23 DN25 DP25 DJ27 DP30` | LEDs, off | 1.1 V |
| `UART_TX` | `PIN_H16` | `GPIO_0[0]` = JP1 pin 1 | 3.3-V LVCMOS |

- Connect an external **3.3 V USB-UART adapter** RXD to JP1 pin 1 and GND to
  JP1 pin 12 or 30; 115200 8N1, TX only. The board's Type-C UART-to-USB bridge
  is wired to HPS UART pins, not FPGA fabric.
- Reset is asserted by the Agilex 5 Reset Release IP
  (`altera_s10_user_rst_clkgate.sv`, instantiated under `QUARTUS_SYNTH`) and by
  `KEY[0]`; the combined reset is synchronized into the clock domain.
- Logical LEDs: `LEDR[0]` heartbeat, `LEDR[1]` firmware PASS,
  `LEDR[2]` firmware FAIL. Only a successful aligned full-word `tohost` write
  changes status: 1 is PASS, other nonzero values are FAIL, 0 clears status.
  Reset clears LEDs but retains completed RAM writes. This board variant skips
  external IRQ.

Local Quartus Prime Pro 26.3.1 compile/timing on this board: successful;
setup slack +9.650 ns, hold slack +0.095 ns at 50 MHz; 2,955 ALMs, 3,261
registers, 64 M20K blocks. Hardware bring-up shows heartbeat blinking, PASS
lit, FAIL off. The external UART transcript capture and standalone flash boot
are still pending.

## Prepared project

- The board supports only `0x80000000`-`0x8001ffff` (128 KiB), with reset at
  `0x80000000`, trap entry at `0x80000100`, and `tohost` at `0x80001000`.
  These constraints do not restrict ordinary simulators or ACT.
- Board-only timing is 50 MHz (20 ns SDC) with UART divisor 434. The platform
  and local RAM reset together. RTL relies on configuration initializing the
  synchronizer and release registers to zero and on a valid clock after
  configuration. A sampled KEY[0] press restarts the release hold.
- Preparation verifies ELF headers, segments, reset/trap entry bytes and linker
  RAM/stack symbols. It generates the QSF, SDC, RTL config, a complete 32,768-word
  `firmware.hex`, and `provenance.json` with Gate H status and source/input hashes.

## Reproduce preparation and digital checks

Use an already available GNU cross toolchain with `make fpga-prep`, setting
`CROSS_COMPILE` if needed. The existing `kv32-toolchains:local` container can
also run `make fpga-prep` with the repo mounted read/write under `/work/kv32`.
From the repository root with native Verilator and the existing slang image:

```bash
make fpga-prep FPGA_OUT="$PWD/build/de25-review"
python3 -B tests/run_platform_review.py --self-test
python3 -B tests/run_platform_review.py --board-dir "$PWD/build/de25-review" \
  --out "$PWD/build/de25-review-evidence" --synth
```

The review script verifies the prepared source table and digests, simulates
real firmware with and without randomized init, exercises fault injection and
response backpressure, and can check the board top in generic Yosys synthesis.
An inferred byte-enabled RAM with the correct initialization does not establish
Quartus M20K mapping, resources, pin/bank compatibility, post-configuration POR,
or physical bring-up. These remain separate Gate H evidence items.

## Questa RTL simulation (FPGA load image)

After `make fpga-prep`, run from the prepared directory with Questa on `PATH`:

```bash
cd build/fpga/de25_nano
vlib work
vlog -sv -work work +incdir+generated ../../../rtl/kv32_pkg.sv \
  ../../../rtl/kv32_csr.sv ../../../rtl/kv32_compressed.sv \
  ../../../rtl/kv32_ifu.sv ../../../rtl/kv32_mem_arbiter.sv \
  ../../../rtl/kv32_decoder.sv ../../../rtl/kv32_alu.sv \
  ../../../rtl/kv32_gpr.sv ../../../rtl/kv32_exu.sv \
  ../../../rtl/kv32_lsu.sv ../../../rtl/kv32_commit.sv \
  ../../../rtl/kv32_core.sv ../../../rtl/kv32_pma.sv \
  ../../../rtl/kv32_mmio.sv ../../../rtl/kv32_platform.sv \
  ../../../rtl/kv32_ram.sv altera_s10_user_rst_clkgate.sv \
  kv32_de25_top.sv ../../../sim/kv32_de25_tb.sv
vsim -c -voptargs="+acc" kv32_de25_tb -do "run -all; quit -f"
```

The testbench loads `firmware.hex` through the synthesizable RAM `INIT_FILE`,
drives the 50 MHz clock and the KEY[0] reset path, decodes the 115200 8N1 UART
stream, and checks the status LEDs across a power-on reset and a second reset
after PASS. Expected result: `KV32_QUESTA_PASS`.

## Limitations / remaining

- External 3.3 V USB-UART adapter required on JP1 pin 1 + GND (the Type-C
  UART-to-USB bridge is HPS-only); serial transcript capture is pending.
- JTAG programming is volatile; a flash image/programming flow is still needed
  if the board must boot standalone after power-up.
- Formal Gate H evidence review remains pending even though local Quartus
  fit/timing and LED/KEY bring-up pass.
