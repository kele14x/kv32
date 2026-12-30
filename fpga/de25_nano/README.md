# KV32 M2 on Terasic DE25-Nano (Gate H preparation)

**Gate H is blocked. The generated project is not approved for programming.**
The QSF retains inherited, unverified location and I/O-standard assignments;
UART_TX is a placeholder. Do not use them as wiring instructions. Confirm the
board revision, target device, official schematic/reference QSF and bank supplies
before correcting or approving assignments. Quartus Fitter/I/O checks, TimeQuest
50 MHz setup/hold, and authorized hardware tests are still required.

The proposed target is the Agilex 5 **A5EB013BB23B** with Quartus Prime Pro on
Linux/Windows. Preparation and generic simulation/synthesis may run without
Quartus. Neither validates I/O electrical compatibility or physical timing.

## Prepared project

- The board supports only `0x80000000`–`0x8001ffff` (128 KiB), with reset at
  `0x80000000`, trap entry at `0x80000100`, and `tohost` at `0x80001000`.
  These constraints do not restrict ordinary simulators or ACT.
- Board-only timing is 50 MHz (20 ns SDC) with UART divisor 434. The platform
  and local RAM reset together. RTL relies on configuration initializing the
  synchronizer and release registers to zero and on a valid clock after
  configuration. A sampled KEY[0] press restarts the release hold.
- Logical outputs: LEDR[0] heartbeat, LEDR[1] PASS, LEDR[2] FAIL, active low.
  Only a successful aligned full-word `tohost` write changes status: 1 is
  PASS, other nonzero values are FAIL, and 0 clears status. Reset clears LEDs
  but retains completed RAM writes. This board variant skips external IRQ.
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
