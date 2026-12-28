# KV32 — Milestone 1 Design Specification

**Status:** implementation baseline. RTL for checkpoints A–E (RV32I, Zicsr/M-mode, interrupt platform, A extension) exists and passes the in-repository Verilator regression; Sail/ACT4 differential testing, synthesis and FPGA gate F remain open. This document remains the design contract; implementation evidence lives in the regression results, not here.

This document makes the previously agreed recommendations concrete. It specifies a single-hart, multicycle, machine-mode RV32IAC core and its minimal simulation platform. It is a design contract, not evidence of implemented or verified hardware.

## 1. Scope and architectural baseline

| Item | M1 decision |
|---|---|
| ISA | RV32I 2.1 + A 2.1 + C 2.0 (integer RV32C) + Zicsr 2.0 |
| Privileged architecture | Machine ISA 1.13; M-mode only |
| Specification baseline | RISC-V ratified manual release `20250508`, commit `584390d9d872835b1bc45ab9ea946b56db3ad485` |
| Execution | In order, multicycle, one instruction in flight, no speculation |
| State | 32-bit PC, addresses and integer registers; `x0 = 0`; `mhartid = 0` |
| Byte order and alignment | Little-endian; IALIGN=16; naturally aligned data accesses only |
| Memory | Unified uncached RAM; one outstanding transaction globally; no posted writes |
| Atomics | Word LR/SC and all nine word AMOs, in RAM only |
| Interrupts | Machine external, software and timer, sampled as synchronous levels |
| Implementation | Synthesizable SystemVerilog; synchronous active-high reset |
| Initial software | Bare-metal, ILP32; preinitialized RAM |
| Not included | U/S/H modes, MMU, PMP, caches, DMA, external debug, M/F/D, Zifencei, Zicntr/Zihpm user counter aliases, Zacas, Zabha |

Here `M` in an ISA extension name means multiplication/division, not machine privilege. `misa` advertises I, A and C; Zicsr has no dedicated `misa` bit.

The word **must** below defines the KV32 implementation contract. Some choices are intentionally stronger than the ISA: fully ordered accesses, no spurious SC failures, deterministic CSR reset values, and illegal-instruction traps for unsupported/reserved encodings except where the ISA requires forward-compatible behavior.

### 1.1 Decisions made here

- Default RAM is 128 KiB at `0x80000000`.
- Reset PC is `0x80000000`; reset trap vector is `0x80000100`.
- Direct-mode traps only; no vectored `mtvec` mode.
- `WFI` is a legal NOP. FENCE is conservatively fully ordered.
- `FENCE.I` is illegal because Zifencei is absent.
- Address-related exceptions report the relevant address in `mtval`; all illegal-instruction exceptions set `mtval=0`.
- Machine cycle/retirement counters and `mcountinhibit.CY/IR` are implemented; HPM counter/selector addresses are fixed-zero stubs.
- UART is transmit-only. No PLIC or board-specific peripherals are required.
- FPGA device, clock target, pinout and vendor RAM wrapper remain integration choices, not architectural blockers.

## 2. Core/platform boundary and reset

### 2.1 Logical partition

```text
kv32_platform
  +-- kv32_core
  |     +-- control / PC / instruction register
  |     +-- decoder and immediate generation
  |     +-- 32 x 32 register file
  |     +-- ALU / branch decisions
  |     +-- LSU / atomic sequencer / reservation
  |     +-- CSR bank / trap and interrupt control
  |     +-- architectural event trace
  +-- combinational physical-memory-attribute checks
  +-- single-outstanding request/response fabric
  +-- RAM
  +-- timer / software-interrupt registers
  +-- transmit-only UART
```

These are logical responsibilities, not a requirement to create one RTL file per box. Board-specific bus bridges and clock-domain crossings stay outside the core.

The core has a native memory port, a side-effect-free PMA query interface, three interrupt inputs, reset/clock, and a verification event port. There are no coherency or external reservation-invalidation inputs in M1.

### 2.2 Reset contract

- Reset is sampled on the rising clock edge. Hold it for at least two rising edges.
- Reset the core, fabric and local peripherals together. Independent core reset with a live transaction is unsupported.
- While reset is asserted, memory request/response valid signals and event-valid are zero. No handshake or peripheral operation occurs.
- Reset clears all in-flight state and the LR reservation. The first post-reset action is an instruction-boundary check followed by a fetch at `RESET_PC`.
- All GPRs reset to zero; `x0` also suppresses all subsequent writes. This deterministic GPR reset is a KV32 choice.
- CSR and peripheral reset values are defined in their tables below. Interrupt-pending CSR values reflect their inputs, not a promised core-local zero.
- Reset does not clear or reload RAM. The simulation loader or FPGA initialization mechanism installs the boot image before reset is released.
- A transaction accepted before reset may already have produced an effect. Reset is not a rollback operation. The coherent platform reset must prevent any stale response or delayed uncommitted operation from appearing in the new execution epoch.
- `kv32_platform` keeps RAM behind its native external port and has no transaction IDs. It masks RAM responses while reset is asserted and while no RAM request is pending, but it cannot distinguish a late pre-reset response from the response to a new post-reset request. The external RAM (or bridge) must therefore be reset with the platform and must never present a response for a request accepted before reset; otherwise it must discard such responses itself.
- The board wrapper owns reset synchronization and synchronization of asynchronous interrupt sources. No asynchronous input enters core control directly.

## 3. Physical memory map and boot image

### 3.1 Regions

| Region | Address/range | Access policy | Atomic policy |
|---|---|---|---|
| Unified RAM | `[0x80000000, 0x80020000)` by default | R/W/X; bytes, halfwords, words; instruction fetches are halfword parcels | LR/SC and all word AMOs |
| Timer/software interrupt aperture | `[0x02000000, 0x02010000)` | Only listed registers; aligned 32-bit data accesses; no execution | None |
| UART aperture | `[0x10000000, 0x10001000)` | Only listed registers/access forms; no execution | None |
| Everything else | All remaining addresses | Access fault | None |

A peripheral aperture is not a promise that every offset exists. Reserved offsets, unsupported widths, reads of write-only registers and writes of read-only registers produce access faults with no side effects.

`RAM_BYTES` is a platform elaboration parameter, default `0x00020000`, word-aligned and at least `0x400`. Keep the base address fixed for M1. The complete transfer must fit inside the selected region; use widened arithmetic for range checks so overflow cannot wrap an invalid span into a valid one. RTL, PMA checks, linker configuration and test configuration must use the same RAM size.

RAM is idempotent and supports arithmetic AMOs and eventual LR/SC reservations (`AMOArithmetic`, `RsrvEventual`). MMIO supports neither (`AMONone`, `RsrvNone`). No other master, DMA engine, debugger or host writer may access RAM while the hart runs. Loading and inspection happen while execution is held in reset or stopped by the testbench.

### 3.2 PMA query

Permission checking must be possible without issuing a bus transaction, including for a reservation-failed SC. The platform exposes a combinational, side-effect-free query:

| Signal | Direction relative to core | Meaning |
|---|---|---|
| `pma_valid` | Out | Query is meaningful |
| `pma_addr[31:0]` | Out | Effective byte address |
| `pma_size[1:0]` | Out | 0=byte, 1=halfword, 2=word; 3 invalid |
| `pma_kind[2:0]` | Out | 0=FETCH, 1=LOAD, 2=STORE, 3=LR, 4=SC, 5=AMO; 6/7 invalid |
| `pma_allow` | In | Entire transfer is permitted for this operation |

`AMO` requires read and write permission and AMO support; `LR` requires read permission and LR/SC support; `SC` requires write permission and LR/SC support. All atomics are word-sized. `FETCH` requires execute permission. Peripheral readiness, such as UART busy, does not change permission.

The core checks alignment before consulting `pma_allow` for exception selection. PMA attributes are static while running. The fabric independently enforces the same region/register rules as a protection against erroneous requests; it is not a replacement for the core's preflight checks.

### 3.3 Boot layout and software ABI

- `RESET_PC = 0x80000000`.
- `MTVEC_RESET = 0x80000100`, Direct mode.
- Reserve `[RAM_BASE, RAM_BASE+0x100)` for the reset entry and `[RAM_BASE+0x100, RAM_BASE+0x200)` for the trap entry. These may contain jumps to larger handlers.
- Place ordinary `.text` at or above `RAM_BASE+0x200`; then read-only data, data and BSS according to the linker script.
- Initialize `sp` to the 16-byte-aligned RAM limit, `gp` as required by the toolchain, and BSS before entering C.
- Supply a valid trap entry in the preloaded image. Firmware must not assume an invalid `mtvec` will invoke a hardware fallback handler.
- Use `-march=rv32iac_zicsr -mabi=ilp32`. Startup/runtime objects and libraries must match these extensions; audit the linked image, not only compiler flags.
- No ROM loader, serial loader, semihosting service or runtime RAM modification by the host is implied.
- Self-modifying code is not a software portability promise. The design has no prefetch/cache, but it still rejects FENCE.I.

For tests, reserve a word-aligned RAM symbol `tohost`, initially zero. The simulation monitor observes successful stores to that symbol: value 1 means PASS; other nonzero values encode FAIL. This is a testbench convention, not a CSR or extra hardware peripheral. A simulation watchdog reports a test timeout; it must not synthesize a CPU access fault.

## 4. Native memory transaction contract

### 4.1 Signals

| Signal | Driver | Meaning |
|---|---|---|
| `req_valid` | Core | Request is presented |
| `req_ready` | Platform | Request may be accepted |
| `req_addr[31:0]` | Core | Original effective **byte** address, not rounded down |
| `req_write` | Core | 1=write, 0=read |
| `req_size[1:0]` | Core | 0=byte, 1=halfword, 2=word |
| `req_wdata[31:0]` | Core | Store data shifted into its addressed word lanes |
| `req_wstrb[3:0]` | Core | Enabled write lanes; zero for reads |
| `req_instr` | Core | 1=instruction fetch; always halfword read |
| `rsp_valid` | Platform | Completion response is presented |
| `rsp_ready` | Core | Response will be consumed |
| `rsp_rdata[31:0]` | Platform | Read data in addressed word lanes; zero for writes/errors |
| `rsp_error` | Platform | 1=access failed, with no architectural memory/peripheral effect |

`req_fire = req_valid && req_ready`; `rsp_fire = rsp_valid && rsp_ready`, sampled at rising edges.

### 4.2 Rules

1. At most one request may be outstanding globally, including fetch, ordinary data and AMO phases. There are no transaction IDs.
2. A request is accepted only at `req_fire`. The core must hold all request fields and valid stable while waiting for acceptance.
3. An accepted request cannot be cancelled or replayed. The core deasserts `req_valid` after acceptance and waits for its response.
4. A response cannot be accepted on the request-acceptance edge: minimum response latency is one clock. Zero-cycle combinational response is not supported.
5. The platform returns exactly one response per accepted request and holds valid, error and data stable until `rsp_fire`.
6. The core asserts `rsp_ready` throughout a response-wait state and nowhere else. No new request is accepted on a response edge in M1.
7. For the local platform, the memory/peripheral effect occurs exactly at a successful `rsp_fire`; an error response causes no effect. Successful MMIO reads perform their specified read effect only once at that edge.
8. A store response means the specified memory/register update is committed and ordered before later requests. A bridge that acknowledges a buffered store before this guarantee is met is incompatible.
9. The platform must not return an error after a partial write or after an externally visible read side effect. Error responses are precise failures, not merely transport status.
10. Response latency and request backpressure may vary. The platform is responsible for eventual completion under normal operation. The core has no transaction timeout.
11. An unresponsive bus can stall the hart indefinitely, including interrupt delivery. A future timeout mechanism would need cancellation/no-late-effect guarantees before it could produce a precise trap.
12. These are clocked state-transition guarantees. Physical UART transmission may follow acceptance into its transmit register; FENCE does not mean waiting for an external pin waveform to finish.

An external protocol adapter is acceptable only if it preserves these rules. A generic bus error signal alone is not proof that rule 9 holds.

### 4.3 Data lanes

Let `lane = req_addr[1:0]`, and `word_base = req_addr & 0xFFFFFFFC`.

| Access | Alignment | Write strobes | Write data |
|---|---|---|---|
| Byte | Any | `0001 << lane` | `rs2 << (8*lane)` |
| Halfword | `addr[0]=0` | `0011 << lane` | `rs2 << (8*lane)` |
| Word | `addr[1:0]=0` | `1111` | `rs2` |

Read responses put each requested byte in its word lane; unrequested lanes are ignored by the core (the simulation model drives them as zero). Load extraction shifts right by `8*lane`, then applies LB/LH sign extension or LBU/LHU zero extension. LW and atomic reads use the full word. Instruction reads select the halfword at `req_addr[1]`; physical RAM may return the complete word without implying an architectural transfer of neighboring bytes.

The platform must not read neighboring MMIO bytes merely because the response is 32 bits wide. `req_size` and byte address identify the actual read transfer. Misaligned data accesses never reach the bus and are not split. A 32-bit instruction uses two separately checked halfword fetches, including when it crosses a word boundary.

### 4.4 Example store timing

```text
Edge                 A      B      C      D      E
req_valid            1      1      1      0      0
req_ready            0      0      1      -      -
req_fire             0      0      1      0      0
rsp_valid            0      0      0      0      1
rsp_ready            0      0      0      1      1
rsp_fire             0      0      0      0      1
request fields       identical through C
memory write                                      once, if !rsp_error
```

The instruction retires at the following COMMIT edge. No interrupt, younger instruction or new fault may intervene between the successful store response and its guaranteed retirement.

## 5. Execution, completion and traps

### 5.1 Architectural state and temporary state

Architectural state consists of GPRs, PC, implemented CSRs, the architecturally relevant memory state and LR reservation state. Keep these distinct from:

- `inst_pc`, the address of the current instruction;
- expanded `inst_word`, original encoding, instruction length and validity;
- latched `rs1`/`rs2` values and effective address;
- pending destination/result and `next_pc`;
- AMO original word and prospective replacement;
- pending synchronous cause and trap value.

Latch source values before destination writeback. Register overlap must not corrupt jump targets, CSR inputs, store data or atomic operands.

### 5.2 FSM

```text
RESET -> BOUNDARY
BOUNDARY --eligible interrupt------------------------------> TRAP
         --fetch preflight failure-------------------------> TRAP
         --otherwise--> FETCH_REQ -> FETCH_WAIT
FETCH_WAIT --response error----------------------------------> TRAP
           --compressed/complete/unsupported long-----------> DECODE
           --first parcel of 32-bit instruction-------------> FETCH_CHECK
FETCH_CHECK --second-parcel preflight failure----------------> TRAP
            --otherwise-------------------------------------> FETCH_REQ
DECODE --illegal--------------------------------------------> TRAP
       --legal--> EXECUTE
EXECUTE --ALU/branch/CSR/FENCE/WFI/MRET----------------------> COMMIT
        --synchronous exception----------------------------> TRAP
        --load/store/LR/SC write--> MEM_REQ -> MEM_WAIT
                                           error ----------> TRAP
                                           success --------> COMMIT
        --reservation-failed SC----------------------------> COMMIT
        --AMO--> AMO_READ_REQ -> AMO_READ_WAIT -> AMO_EXEC
                                      error ----------------> TRAP
                 AMO_EXEC -> AMO_WRITE_REQ -> AMO_WRITE_WAIT
                                                 error -----> TRAP
                                                 success ---> COMMIT
COMMIT -> BOUNDARY
TRAP   -> BOUNDARY at mtvec.BASE
```

This is an FSM, not a pipeline. Fetch preflight and aligned PC checks occur before issuing fetch. No instruction fetch interleaves with an AMO. A response error always selects TRAP instead of COMMIT.

### 5.3 Successful retirement

At a COMMIT edge:

- Apply the destination write if `rd != 0`.
- Apply any explicit CSR write or MRET state change.
- Set architectural PC to `next_pc`.
- Apply pending successful-LR reservation establishment where relevant.
- Increment `minstret` if enabled, except when an explicit write to that counter overrides the increment.
- Emit exactly one RETIRE event.

All potentially faulting work must have completed before COMMIT. Stores and AMOs have an earlier irrevocable memory point at their successful response; once that occurs, retirement is guaranteed unless a platform reset terminates the execution epoch. There is no later permission check or optional exception that can undo that success.

Successful LR sets/replaces the reservation at COMMIT. Stores/AMO writes clear an overlapping reservation at successful response. SC consumes its reservation as described in section 9.

### 5.4 Exception entry

A synchronous exception does not retire, does not write a destination GPR, and does not perform an explicit CSR instruction write. Trap-entry CSR writes are intended effects, and `mcycle` may continue advancing.

At the TRAP edge:

```text
mepc         <- inst_pc for synchronous exceptions, resume_pc for interrupts
mcause       <- selected cause
mtval        <- selected trap value
mstatus.MPIE <- old mstatus.MIE
mstatus.MIE  <- 0
mstatus.MPP  <- 3
reservation <- invalid
PC           <- mtvec.BASE
```

Emit one EXCEPTION or INTERRUPT event. Trap entry does not increment `minstret`, acknowledge an interrupt source, or modify `mscratch`. A fault while fetching a handler causes another ordinary M-mode trap; double-trap extensions are absent.

### 5.5 Exception matrix and priority

| Condition | Cause | `mepc` | `mtval` | Forbidden effect |
|---|---:|---|---|---|
| Taken branch/JAL/JALR misaligned target | 0 | Control-transfer PC | Computed target after JALR bit-0 clearing | Link write / target fetch |
| Instruction fetch permission/bus fault | 1 | Instruction-start PC | Faulting halfword address | Decode/retirement |
| Illegal encoding or CSR access | 2 | Instruction PC | 0 | CSR/GPR/memory write |
| EBREAK | 3 | EBREAK PC | 0 | Retirement |
| Load/LR address misaligned | 4 | Instruction PC | Effective address | Bus request |
| Load/LR access fault | 5 | Instruction PC | Effective address | GPR update |
| Store/SC/AMO address misaligned | 6 | Instruction PC | Effective address | Bus request |
| Store/SC/AMO access fault | 7 | Instruction PC | Effective address | GPR update / memory write |
| ECALL in M-mode | 11 | ECALL PC | 0 | Retirement |

AMO errors in **either** the read or write phase use cause 7. There are no page faults, U/S ECALL causes or debug-entry events in M1.

Resolve applicable synchronous conditions in this order:

1. Instruction-fetch alignment/access check or fetch-response failure, before decode. A misaligned current PC is unreachable after valid reset, masked `mepc` and checked control transfers; assert this invariant.
2. Illegal instruction/CSR access, before interpreting operands as an access.
3. Control-transfer target misalignment, or ECALL/EBREAK for their respective legal instruction classes.
4. Data misalignment, before PMA/permission failure.
5. Data PMA/permission failure, before issuing a transaction.
6. Response-reported access failure.

Several entries cannot occur for the same instruction; this ordering still prevents decoder or address-check races. Malformed AMO plus bad address is illegal instruction; a legal misaligned AMO to unmapped space is cause 6.

At BOUNDARY, an eligible interrupt wins before starting the next fetch. Once an instruction has started, it completes or raises its synchronous exception before any interrupt is considered. Do not invent a synchronous fault for an instruction that was never fetched.

### 5.6 Control-flow details

- All arithmetic on PC and effective addresses wraps modulo `2^32`; region-span validation must not wrap.
- Branch/JAL target is `inst_pc + sign_extended_offset`.
- JALR target is `(old_rs1 + sign_extended_imm12) & 0xFFFFFFFE`.
- Targets require only halfword alignment (IALIGN=16). Encoded branch/JAL targets and bit-0-cleared JALR targets always satisfy it; a not-taken branch never traps for its encoded target.
- JAL/JALR return `inst_pc+instruction_length`: 2 for C.JAL/C.JALR and 4 for ordinary JAL/JALR.
- An aligned jump to inaccessible memory retires, including its link write. A subsequent fetch faults at the target PC if no intervening interrupt is taken.
- ECALL and EBREAK save their own PC; a handler decides whether to advance `mepc`.

## 6. Instruction legality and behavior

Fetch the first 16-bit parcel at PC. If bits `[1:0]` are not `11`, expand the integer RV32C encoding into a base instruction and retain length 2. Otherwise, bits `[4:2] != 111` require a second parcel at PC+2, concatenated into a 32-bit instruction of length 4; check permission and response status for each parcel independently. Longer prefixes trap after the first parcel without an extra fetch. No interrupt is sampled between parcels.

RV32C supports C.ADDI4SPN, C.LW/C.SW, C.NOP/C.ADDI, C.JAL, C.LI, C.ADDI16SP/C.LUI, C.SRLI/C.SRAI/C.ANDI, C.SUB/C.XOR/C.OR/C.AND, C.J, C.BEQZ/C.BNEZ, C.SLLI, C.LWSP/C.SWSP, C.JR/C.JALR, C.MV/C.ADD and C.EBREAK. Architectural HINTs execute without changing architectural state except PC and counters. Reserved encodings, zero immediates where forbidden, C.LWSP with rd=x0, C.JR with rs1=x0, RV32 shifts with bit 12 set, RV64 arithmetic forms and compressed floating-point encodings trap as illegal.

For standard 32-bit encodings, opcode means bits `[6:0]`, funct3 `[14:12]`, and funct7 `[31:25]`. Instruction words outside the whitelist below trap with cause 2. Every illegal-instruction exception, including illegal CSR accesses and unsupported instruction lengths, sets `mtval=0`. The event trace retains the original encoding, zero-extended for 16-bit instructions, rather than the expanded word.

### 6.1 RV32I decode matrix

| Opcode | Legal selector | Operation | Additional checks/effects |
|---|---|---|---|
| `0x37` | Any upper immediate | LUI | `rd = imm20 << 12` |
| `0x17` | Any upper immediate | AUIPC | `rd = inst_pc + (imm20 << 12)` |
| `0x6F` | J immediate | JAL | Target alignment; link is PC+4 |
| `0x67` | funct3=0 | JALR | Clear target bit 0, then check alignment |
| `0x63` | funct3=0/1/4/5/6/7 | BEQ/BNE/BLT/BGE/BLTU/BGEU | Signed only for BLT/BGE; check target only when taken |
| `0x03` | funct3=0/1/2/4/5 | LB/LH/LW/LBU/LHU | Alignment, read permission, response status |
| `0x23` | funct3=0/1/2 | SB/SH/SW | Alignment, write permission, response status |
| `0x13` | funct3=0/2/3/4/6/7 | ADDI/SLTI/SLTIU/XORI/ORI/ANDI | Sign-extend the 12-bit immediate, including SLTIU |
| `0x13` | funct3=1, funct7=0 | SLLI | Shift amount bits `[24:20]` |
| `0x13` | funct3=5, funct7=0/0x20 | SRLI/SRAI | Shift amount bits `[24:20]` |
| `0x33` | funct7=0, funct3=0..7 | ADD/SLL/SLT/SLTU/XOR/SRL/OR/AND | Register shifts use `rs2[4:0]` |
| `0x33` | funct7=0x20, funct3=0/5 | SUB/SRA | All other funct3 values with this funct7 are illegal |
| `0x0F` | funct3=0 | FENCE family | Rules below; do not reject reserved FENCE fields |
| `0x73` | Exact fixed encodings or legal Zicsr funct3 | SYSTEM | See below |
| `0x2F` | Word atomic whitelist | LR/SC/AMOs | See section 9 |

Check the whole funct7 for OP and immediate shifts, not only bit 30. In RV32 shifts, bit 25 must have the specified zero value; a six-bit shift amount is not accepted.

Immediate extraction:

```text
I = sign_extend(inst[31:20])
S = sign_extend({inst[31:25], inst[11:7]})
B = sign_extend({inst[31], inst[7], inst[30:25], inst[11:8], 1'b0})
U = {inst[31:12], 12'b0}
J = sign_extend({inst[31], inst[19:12], inst[20], inst[30:21], 1'b0})
```

Integer overflow does not trap. All GPR results truncate to 32 bits. Comparison results are 0 or 1. `rd=x0` discards a result, not the instruction's required accesses, faults or atomic effects.

### 6.2 FENCE and HINTs

Accept every opcode `0x0F`, funct3=0 encoding. Ignore `rd` and `rs1`, even when nonzero. Treat all `fm`, predecessor and successor combinations conservatively as a full `IORW -> IORW` fence; reserved FENCE configurations must not trap.

- `FENCE.TSO` (`0x8330000F`) is accepted as a stronger full fence; Ztso is not advertised.
- `PAUSE` (`0x0100000F`) is accepted with no added delay; Zihintpause need not be advertised for this base encoding to remain legal.
- With no buffering, speculation or outstanding preceding access, FENCE needs no bus request. This relies on the platform completion/ordering contract.
- Other MISC-MEM funct3 values, including FENCE.I, are illegal.
- Legal computational HINTs remain legal no-ops with their ordinary retirement/counter effects. An unsupported instruction does not become legal merely because `rd=x0`.
- Semihosting shift HINTs receive no special service; EBREAK still traps.

### 6.3 Fixed SYSTEM instructions

| Full instruction word | Meaning | Behavior |
|---|---|---|
| `0x00000073` | ECALL | Exception 11 |
| `0x00100073` | EBREAK | Exception 3 |
| `0x30200073` | MRET | Return as specified below |
| `0x10500073` | WFI | Legal NOP, advances PC by 4 and retires |

Match all 32 bits. Nonzero reserved operands and unselected privileged instructions are illegal.

MRET sets `PC=mepc`, `MIE=old MPIE`, `MPIE=1`, and keeps `MPP=3`, because M is the least privileged supported mode. It clears the reservation as a KV32 choice. It does not clear `mcause`, `mtval` or `mscratch`. MRET itself retires before a newly enabled interrupt is taken.

### 6.4 Zicsr instructions

Zicsr uses opcode `0x73`, CSR address `[31:20]` and the following funct3 values. Let `old` be the CSR value immediately before its COMMIT edge; the register source is the latched pre-writeback GPR value, while `uimm=inst[19:15]` is zero-extended.

| funct3 | Operation | Read intent | Write intent | Candidate value |
|---:|---|---|---|---|
| 1 | CSRRW | `rd != x0` | Always | `rs1_value` |
| 2 | CSRRS | Always | Encoded `rs1 != x0` | `old OR rs1_value` |
| 3 | CSRRC | Always | Encoded `rs1 != x0` | `old AND NOT rs1_value` |
| 5 | CSRRWI | `rd != x0` | Always | `uimm` |
| 6 | CSRRSI | Always | `uimm != 0` | `old OR uimm` |
| 7 | CSRRCI | Always | `uimm != 0` | `old AND NOT uimm` |

When a read is requested and `rd!=0`, return `old`. Suppressed reads must not trigger read effects. M1 CSRs have no read-triggered side effects.

Validate address existence and access class before any writeback. Every access to an absent CSR is illegal in KV32, including forms suppressing a read or discarding a result. Writes to read-only addresses trap; writes to read-only fields of read/write-addressed CSRs are accepted and ignored as specified.

A nonzero `rs1` register containing zero still requests a write for CSRRS/CSRRC. Consequently it faults on a read-only CSR. Encoded `rs1=x0` suppresses that write and permits reading the same implemented CSR.

## 7. Complete CSR contract

Unless explicitly listed, a CSR address is absent and accessing it traps. All values are hexadecimal. Software writes below receive the candidate produced by the Zicsr operation, then apply the listed mask/canonicalization. Trap and MRET updates are separate hardware operations.

### 7.1 Status, interrupt and trap CSRs

| Address | Name | Reset/read value | Software-write behavior |
|---|---|---|---|
| `0x300` | `mstatus` | `0x00001800` | Result `0x1800 OR (candidate AND 0x88)`; only MIE[3] and MPIE[7] writable |
| `0x301` | `misa` | Constant `0x40000105` | Accepted, ignored; MXL=1, I=1, A=1, C=1 |
| `0x304` | `mie` | 0 | Mask `0x00000888`: MSIE[3], MTIE[7], MEIE[11] |
| `0x305` | `mtvec` | `0x80000100` | `candidate AND 0xFFFFFFFC`; Direct mode only |
| `0x310` | `mstatush` | Constant 0 | Accepted, ignored; little-endian MBE=0 |
| `0x320` | `mcountinhibit` | 0 | Mask `0x00000005`: CY[0], IR[2] |
| `0x340` | `mscratch` | 0 | Full 32-bit RW |
| `0x341` | `mepc` | 0 | `candidate AND 0xFFFFFFFE`; bit 1 preserved |
| `0x342` | `mcause` | 0 | Supported WLRL codes with deterministic canonicalization below |
| `0x343` | `mtval` | 0 | Full 32-bit RW |
| `0x344` | `mip` | Live synchronized input levels | Software writes accepted, ignored; writable mask zero |

`mstatus.MPP=3` at all times. All unlisted status fields, including MPRV, FS, VS, XS and SD, read zero. No lower-mode privilege/interrupt state exists.

`mip = (irq_meip << 11) OR (irq_mtip << 7) OR (irq_msip << 3)`; only these three bits can read one. Pending inputs are not latched or cleared by a CSR access or trap entry.

`mcause` bit 31 is Interrupt; bits `[30:0]` are the architectural WLRL Exception Code. KV32 chooses this deterministic behavior for software writes:

- With Interrupt=0, legal codes are `{0,1,2,3,4,5,6,7,11}`; other complete 31-bit code values map to 0.
- With Interrupt=1, legal codes are `{3,7,11}`; other complete 31-bit code values map to 3.
- Preserve the proposed Interrupt bit. Do not truncate an invalid code to a legal low nibble.
- Writing `mcause` does not itself cause a trap.

### 7.2 Counters and fixed-zero HPM bank

| Address | Name | Reset | Software-write behavior |
|---|---|---:|---|
| `0xB00` / `0xB80` | `mcycle` / `mcycleh` | 64-bit 0 | Full RW of low/high half |
| `0xB02` / `0xB82` | `minstret` / `minstreth` | 64-bit 0 | Full RW of low/high half |
| `0xB03–0xB1F` | `mhpmcounter3–31` | 0 | Accepted, ignored |
| `0xB83–0xB9F` | `mhpmcounter3h–31h` | 0 | Accepted, ignored |
| `0x323–0x33F` | `mhpmevent3–31` | 0 | Fixed-zero WARL selectors; accepted, ignored |

The pinned machine specification says all HPM counters **should** be implemented and explicitly permits zero counter/selector implementations. KV32 includes the zero stubs rather than depending on an omission interpretation. No functioning HPM events or HPM inhibit bits are provided.

Counter update rules, at every rising edge outside reset:

1. An explicit write to either half overrides the automatic update of that entire counter on that edge. Replace the selected half and preserve the other half's pre-edge value.
2. Otherwise, increment `mcycle` by one if old `mcountinhibit.CY=0`.
3. Otherwise-independent of `mcycle`, increment `minstret` by one only for successful COMMIT with old `mcountinhibit.IR=0`.
4. Counters wrap modulo `2^64`. Inhibition does not prohibit explicit writes.
5. A write to `mcountinhibit` takes effect after that instruction; use the old inhibit bits for its commit-edge increments.
6. Reads return the pre-edge value at COMMIT, before that edge's increment. Do not read a counter in DECODE and write a stale RMW result later.
7. Prior execution/stall cycles of a counter-writing instruction still count toward `mcycle`; only the write edge's automatic update is suppressed.

ECALL, EBREAK, other synchronous faults and interrupt entry do not increment `minstret`. FENCE, WFI, MRET, HINTs and reservation-failed nontrapping SC do retire and normally increment it.

### 7.3 Identification CSRs

| Address | Name | Value | Access |
|---|---|---:|---|
| `0xF11` | `mvendorid` | 0 | Read-only address |
| `0xF12` | `marchid` | 0 | Read-only address |
| `0xF13` | `mimpid` | 0 | Read-only address |
| `0xF14` | `mhartid` | 0 | Read-only address |
| `0xF15` | `mconfigptr` | 0 | Read-only address; no configuration structure |

Zero is used where permitted instead of claiming an assigned vendor/architecture identity. A write attempt to any of these addresses traps even if the candidate equals its existing value.

### 7.4 Explicit omissions

- `mcounteren` (`0x306`): absent in this M-only design; the pinned specification says it should not exist without U-mode.
- `menvcfg/menvcfgh` (`0x30A/0x31A`): absent; these do not exist without U-mode in this baseline.
- `medeleg/mideleg/medelegh`: absent; no delegation or S-mode.
- User counter aliases at `0xC00–0xC1F` and `0xC80–0xC9F`: absent because Zicntr/Zihpm are not selected. M-only alone is not the reason to omit them.
- `mhpmevent3h–31h`: absent without Sscofpmf; do not confuse these with implemented zero counter high halves.
- `0xB01/0xB81`: absent, not `mtime` CSRs. Time is a platform MMIO facility.
- PMP, debug, floating/vector state, supervisor/hypervisor and all other unselected extension CSRs: absent, not blanket read-zero aliases.

## 8. Interrupt and platform peripheral contract

### 8.1 Interrupt recognition

At BOUNDARY, calculate eligibility from current post-commit state:

```text
eligible = mstatus.MIE && ((mie & mip & 0x888) != 0)
priority = MEI before MSI before MTI
```

| Source | Cause | Clearing mechanism |
|---|---:|---|
| Machine external | `0x8000000B` | External source/controller deasserts `irq_meip` |
| Machine software | `0x80000003` | Software clears MMIO `msip[0]` |
| Machine timer | `0x80000007` | Software sets `mtimecmp` above current `mtime`, or otherwise makes comparison false |

Interrupt `mtval=0`; `mepc` is the next unexecuted instruction PC. After MRET or CSR writes affecting interrupt eligibility, perform the boundary check before fetching any further instruction. A read-only `mip` write still proceeds to that check.

A pending input must remain asserted until serviced/cleared; short pulses may be missed while busy. Each source must either be synchronous or be synchronized/stretched by its platform owner. Memory and AMO sequences are not interrupted mid-operation. The response-latency contract consequently bounds interrupt latency only when platform response latency itself is bounded.

An enabled level left pending can immediately retrap after MRET. This is expected, not an automatic acknowledgment mechanism. No PLIC register model is promised; simulation drives an external level explicitly.

### 8.2 Timer and software interrupt registers

| Address | Register | Access | Reset | Semantics |
|---|---|---|---|---|
| `0x02000000` | `msip` | 32-bit RW | 0 | Bit 0 writable; other bits zero; drives `irq_msip` |
| `0x02004000` | `mtimecmp` low | 32-bit RW | `0xFFFFFFFF` | Low half of 64-bit compare |
| `0x02004004` | `mtimecmp` high | 32-bit RW | `0xFFFFFFFF` | High half of 64-bit compare |
| `0x0200BFF8` | `mtime` low | 32-bit RW | 0 | Low half of 64-bit time |
| `0x0200BFFC` | `mtime` high | 32-bit RW | 0 | High half of 64-bit time |

- `mtime` increments once per platform clock when not in reset; it is independent of `mcountinhibit`.
- A successful write to either time half replaces that half, preserves the other pre-edge half, and suppresses the time increment on that edge.
- A read returns a snapshot of the register value visible in the cycle in which the request is accepted (the pre-edge value at the acceptance edge, before that edge's `mtime` increment). The response is presented from the following cycle and holds that snapshot under response backpressure; different half reads are not jointly atomic.
- `irq_mtip = unsigned(mtime >= mtimecmp)`, based on registered values after the latest edge.
- Updating either compare half is immediate at successful response; there is no hidden 64-bit latch or atomic pair.
- Use the RV32 safe compare-update sequence: write low=`0xFFFFFFFF`, then desired high, then desired low.
- Read time as high/low/high and retry if the high halves differ.
- Timer frequency equals the configured platform clock. The reference simulation uses a 10 MHz clock; this is a simulation choice, not an FPGA timing target. Firmware receives the actual configured frequency.

Only word accesses are supported. Other offsets or access widths fault without updating state. These timer addresses are conventional, but the platform is not claiming a full CLINT implementation.

### 8.3 Transmit-only UART

| Address | Register | Allowed access | Meaning |
|---|---|---|---|
| `0x10000000` | `TXDATA` | SB at this exact byte address, or aligned SW | Write low eight source bits as one character |
| `0x10000004` | `STATUS` | Aligned LW only | Bit 0=`TX_READY`; all other bits zero |

Reads of TXDATA, writes of STATUS, halfword accesses and other offsets fault. Atomic/fetch operations fault before reaching the peripheral.

The UART has one transmitter and no FIFO. For a valid TXDATA write while busy, keep `req_ready=0` until the transmitter can reserve the new character. Once accepted, complete the write on a subsequent edge and begin transmission exactly once. STATUS reads remain permitted while transmitting.

Format is 8 data bits, no parity, one stop bit, least-significant data bit first; idle output is high. Reset leaves the transmitter idle and `TX_READY=1`. Initial simulation uses `UART_DIV=87` clocks per serial bit at 10 MHz. The board wrapper may choose another divider with its final clock; firmware does not program a baud register in M1.

The integration test must check both the accepted character sequence and the serial waveform. A slow TXDATA write can delay interrupt recognition under the blocking interface; no nonblocking transmit API is implied.

## 9. A-extension contract

### 9.1 Decode and results

All atomics require opcode `0x2F`, funct3=`010`, and an aligned word address from `rs1`. `aq=inst[26]` and `rl=inst[25]`; all four combinations are accepted.

| funct5 `[31:27]` | Operation | New memory word / result |
|---|---|---|
| `00010` | LR.W | Read word; `rs2` field must be zero; establish reservation |
| `00011` | SC.W | Conditional word write of old `rs2`; return 0 on success, 1 on reservation failure |
| `00001` | AMOSWAP.W | `rs2` |
| `00000` | AMOADD.W | `old_mem + rs2`, modulo `2^32` |
| `00100` | AMOXOR.W | `old_mem XOR rs2` |
| `01100` | AMOAND.W | `old_mem AND rs2` |
| `01000` | AMOOR.W | `old_mem OR rs2` |
| `10000` | AMOMIN.W | Signed minimum of old memory and `rs2` |
| `10100` | AMOMAX.W | Signed maximum of old memory and `rs2` |
| `11000` | AMOMINU.W | Unsigned minimum |
| `11100` | AMOMAXU.W | Unsigned maximum |

Every AMO returns the original memory word, not the replacement. Other funct5 values or widths are illegal, including AMOCAS, byte/halfword atomics and doubleword atomics. A 2.1 consists of Zaamo and Zalrsc; it does not implicitly include Zacas or Zabha.

Decode masks for checking implementations:

- SC/AMOs: `(inst & 0xF800707F) == ((funct5 << 27) | 0x202F)` for a funct5 in the whitelist above.
- LR: `(inst & 0xF9F0707F) == 0x1000202F`, incorporating the required zero `rs2` field through the mask.

### 9.2 Reservation state

Maintain `{valid, word_address}` where `word_address = addr[31:2]`. The reservation covers exactly four bytes. No address value is used as an invalid sentinel.

| Event | Reservation action |
|---|---|
| Reset | Clear |
| Successful LR at COMMIT | Set valid and replace address |
| Any legal SC that reaches reservation evaluation | Consume, whether matching or not |
| Exception or interrupt trap entry | Clear |
| MRET | Clear |
| Successful local SB/SH/SW or AMO overlapping a reserved byte | Clear, even if storing the same value |
| Nonoverlapping local write | Preserve |
| Fetch, ordinary load, ALU instruction, bus wait cycles | Preserve |

A malformed SC encoding traps and clears the reservation through trap entry. An SC alignment/access fault also clears through trap entry. Evaluate SC success from the pre-consumption reservation.

### 9.3 LR and SC sequence

LR checks encoding, alignment and read/LRSC permission, then issues one read. A successful response supplies the destination value; COMMIT establishes the reservation. An error is cause 5 and establishes no reservation.

SC performs:

1. Encoding validation, then word alignment validation.
2. PMA/SC support and write-permission checks, **even when no reservation is valid**.
3. Evaluate whether the valid reservation matches; consume it.
4. On mismatch, issue no bus request, return 1 and retire.
5. On match, issue one full-word store of the saved `rs2` value.
6. On successful store response, return 0 and retire. On error, trap with cause 7; do not return failure code 1 or write `rd`.

No SC may retire unless it has passed memory permission checks. Reservation mismatch requires no physical transaction solely to discover a hypothetical response-time error. Locally known alignment, region or permission failures may not be skipped.

`rd=x0` does not suppress LR/SC memory or reservation behavior. A failed SC to another word consumes the original reservation; a subsequent SC without a new LR must fail.

### 9.4 AMO sequence and precision

1. Validate encoding, word alignment, complete-word bounds, R/W permission and AMO support before the first request.
2. Read the word from side-effect-free RAM.
3. On read error, trap with cause 7 and issue no write.
4. Compute the new word from the latched original value and latched `rs2`.
5. Write the full word without allowing any other request or interrupt entry between the phases.
6. On write error, trap with cause 7; the platform guarantees no byte was modified. Leave `rd` unchanged.
7. On write success, the AMO linearizes at that successful response edge. COMMIT returns the original word and retires.

This CPU-local sequence is atomic only under the no-other-master rule. It is not sufficient for a DMA-capable system; adding concurrent masters requires a reviewed fabric-level exclusion/atomic operation and reservation invalidation design.

### 9.5 Ordering and progress

KV32 fully orders all RAM and MMIO accesses, including atomics with `aq=rl=0`. No earlier transaction remains incomplete and no later access starts before the current instruction completes. This deliberately exceeds the minimum domain-specific `aq/rl` requirements. LR `.rl`-only and SC `.aq`-only remain legal despite being discouraged software idioms.

There are no spurious SC failures: after valid permission/alignment checks, a matching reservation succeeds unless its actual bus write faults. Do not invalidate a reservation because of instruction fetches, elapsed cycles or ordinary stalls.

With eventually completing RAM accesses, an uninterrupted, fault-free constrained LR/SC attempt succeeds. Follow the pinned A specification for constrained-loop instruction restrictions and its maximum of 16 sequentially placed instructions including retry code. An interrupt/exception may clear the reservation and require a retry; no claim of eventual SC success is made under unlimited interrupt storms. The ISA's eventuality alternatives include taking a trap.

## 10. Verification interface and implementation gates

### 10.1 Architectural event interface

Produce a one-cycle event for each retired instruction, synchronous exception or interrupt entry. This is a KV32 trace contract, **not a claim of RVFI compliance**. A future RVFI adapter may consume it. The `TRACE_EN` parameter of `kv32_platform`/`kv32_core` (default 1) may be set to 0 in integrations that do not consume the trace; the payload is then tied to zero so synthesis can remove it, while `event_valid` and simulation assertions are unchanged.

| Field/group | Meaning |
|---|---|
| `event_valid`, `event_kind` | RETIRE, EXCEPTION or INTERRUPT |
| `event_order[63:0]` | Starts at 0 after reset; increments once for every valid event |
| `pc_before`, `pc_after` | Instruction/resume PC and post-event architectural PC |
| `insn_valid`, `insn` | False/zero for fetch faults and interrupts; true for a fetched instruction |
| `rs1_addr/data`, `rs2_addr/data` | Actual consumed operands; zero for unused operands |
| `rd_write`, `rd_addr`, `rd_data` | Successful architectural GPR write; false for x0 or traps |
| `mem_valid`, `mem_kind`, `mem_addr` | Decoded memory operation/effective byte address when available |
| `mem_rmask`, `mem_wmask`, `mem_rdata`, `mem_wdata` | Successful architectural memory effects using bus lane convention |
| `csr_valid`, `csr_addr`, `csr_read`, `csr_rdata`, `csr_write`, `csr_wdata` | Explicit CSR instruction intent/result; normalized effective post-write value |
| `trap_cause`, `trap_tval` | Valid for exception/interrupt events |
| `mstatus`, `mepc`, `mcause`, `mtval` snapshots | Post-event values for trap/MRET/CSR comparison |

For a faulting memory instruction, successful architectural masks are zero; bus activity is checked separately, including an AMO read preceding a write failure. A nontrapping reservation-failed SC has `mem_valid=1`, zero successful masks and `rd_data=1` only when `rd_write=1`. Successful LR has a read mask; successful AMO has read and write masks. Store data is the actual lane-shifted data, not the pre-shift source register.

Unused fields are zero. When `rd_write=0`, both `rd_addr` and `rd_data` are zero. The `rs1/rs2` groups describe GPR sources, so immediate CSR forms report zero in both groups.

Explicit-CSR fields are populated only for successfully retired CSR instructions. For EXCEPTION and INTERRUPT events, all explicit-CSR fields are zero; the fetched instruction identifies any attempted CSR access. CSRRW with a suppressed read reports no read intent. Writes to ignored/fixed CSR fields can have write intent while the normalized CSR result stays unchanged. Trap-entry CSR updates are represented in snapshots, not misreported as an explicit CSR instruction.

Emit events using the state values associated with their clock edge. For counters, CSR read data is pre-edge as specified above; post-event snapshots are post-edge. Add an independent bus monitor for handshakes and peripheral effects; retirement tracing alone cannot prove absence of duplicated stores.

### 10.2 Verification layers

1. **Directed simulation:** decoder, ALU, register file, CSR logic, bus protocol, PMA and atomic sequencing; then instruction/firmware tests.
2. **Architectural tests:** use riscv-arch-test with the selected ACT4 harness and a configuration matching RV32IAC/Zicsr, M-only privilege and the CSR map. Pin exact suite/harness revisions during checkpoint A; record unsupported/out-of-scope cases, never silently drop failures.
3. **Differential testing:** Sail is the primary architectural reference. Configure the pinned ISA/privilege choices and platform behavior. A configured Spike run may be supplementary, not an unreviewed substitute.
4. **Assertions and scoreboards:** handshake accounting, side-effect suppression, trap/retirement exclusivity, reservation updates and atomic exclusion.
5. **Synthesis:** begin after the basic datapath exists; check synthesizability, latches, RAM inference, resource use and eventual board timing.

Use Verilator as the initial simulator. Pin simulator, compiler, reference-model and test-suite versions in the harness before using results as acceptance evidence; no versions are claimed installed or tested by this design document.

Differential comparison must compare events, not simulator cycles. Supply matching interrupt boundaries and MMIO read values to the reference. Cycle/time values require a cycle-aware oracle or explicitly injected samples; do not compare unrelated wall-clock counts. Still verify counter write/read/inhibit and retirement accounting with directed RTL tests. Document every excluded nondeterministic field instead of masking arbitrary mismatches.

### 10.3 Required assertions

- `x0` is always zero; GPR writes are only at successful COMMIT.
- No instruction both retires and takes a synchronous exception.
- Outstanding transaction count is always 0 or 1; every response has an accepted request.
- Request/response payloads remain stable during their respective backpressure.
- No duplicate RAM write, MMIO write or read side effect occurs for a single request.
- No data-misaligned, PMA-denied, reservation-failed SC or unsupported-MMIO-atomic operation issues a forbidden request.
- A response error causes no memory/peripheral mutation in the platform model.
- No interrupt entry occurs with an outstanding request or between AMO phases.
- No AMO write follows a failed AMO read.
- No faulting instruction writes `rd` or performs an explicit CSR write.
- SC status 0 implies exactly one successful matching reserved-word write; status 1 implies no write request.
- Successful local overlapping writes and all trap entries invalidate reservations.
- `minstret` changes only by enabled retirement or explicit software write; `mcycle` follows its separate rule.
- Current PC and `mepc` remain halfword-aligned; the trap-vector target remains word-aligned.
- A successful irrevocable store/AMO response proceeds to exactly one retirement unless reset intervenes.

### 10.4 Directed test matrix

| Area | Required cases |
|---|---|
| Decode | Every legal instruction; exhaustive 16-bit expansion; compressed reserved encodings/HINTs; near-miss funct7/funct3; RV32 shift bit 25; malformed SYSTEM; LR `rs2!=0`; excluded ISA encodings; repeat selected cases with `rd=x0` |
| Integer datapath | Zero, all ones, signed limits, carry/wrap, shift 0/31, signed/unsigned comparisons, source/destination overlap |
| Control flow | Taken/not-taken branches; halfword-aligned targets; JALR raw low bits 00/01/10/11; 2/4-byte links; target fetch fault after jump retirement |
| Loads/stores | Every byte lane, both aligned halfword lanes, sign extension, boundary spans, misalignment vs access-fault priority |
| Bus | Mixed 16/32-bit fetches at both halfword lanes; cross-word 32-bit fetches; RAM-end compressed fetch without overfetch; first/second-parcel faults; independent request/response delays; prolonged stalls; errors before any side effect; reset with an in-flight request; no stale response after reset |
| FENCE/HINT | Nonzero `rd/rs1`; all `fm` values; empty pred/succ; FENCE.TSO; PAUSE; FENCE.I illegal; legal arithmetic HINTs |
| CSRs | Every address/range; masks; ignored vs forbidden writes; absent addresses; zero register index vs nonzero register containing zero; all six operations; rd/rs1 overlap |
| Counters | Low-half rollover; high/low writes; reads at commit; write-vs-increment priority; inhibit transitions; fault/nonfault retirement accounting |
| Traps | Every supported cause; exact mepc/mtval; traps during fetch and both AMO phases; handler faults; MRET state transitions |
| Interrupts | Each source; masked pending; MEI>MSI>MTI; post-CSR and post-MRET reevaluation; pending during memory/AMO waits; retrap while level stays asserted |
| LR/SC | No LR; same/different address; two LRs; repeated SC; failed SC consumes reservation; overlapping byte/halfword store; same-value write; nonoverlap preservation |
| SC validation | No reservation plus misaligned/unmapped/MMIO address; matched write error must trap, not return 1 |
| AMOs | All nine operations and four aq/rl combinations; signed/unsigned limits; add wrap; `rd=x0`; rd=rs1/rs2; read/write phase errors |
| Progress | Uninterrupted constrained loop succeeds; trap between LR/SC loses reservation; MRET clears handler reservation; fetches/stalls do not invalidate |
| Peripherals | Timer rollover, safe compare update, high/low/high reads, width/offset rejection, UART busy/backpressure, accepted bytes and serial waveform |
| Boot/software | Startup/BSS/stack/gp, UART text, trap handler, timer/software interrupts, externally driven interrupt, RAM atomic loop |

Use a controllable memory wrapper to inject response errors without applying writes. Random-latency tests must include zero added wait cycles as well as long delays, but still honor the one-clock minimum response latency. Publish seeds and failing traces for reproducibility.

### 10.5 Acceptance gates

| Gate | Required deliverables/evidence |
|---|---|
| A — Contract/harness | This contract reviewed; shared memory-map constants; pinned tools/tests/models; ELF loading; event and bus monitors; latency/fault injection; minimal boot passes |
| B — RV32I | Instruction and HINT legality tests pass; load/store/control-flow tests pass under stalls/errors; no protocol assertions fail; initial synthesis report reviewed |
| C — M-mode/Zicsr | Complete CSR map, trap precision, counter and MRET tests pass; differential configuration accounts for implementation choices |
| D — Interrupt platform | Timer/software/external source tests pass; bare-metal handler returns correctly; MMIO register-width/error and UART tests pass |
| E — A extension | All AMO/LRSC tests pass including failure paths, ordering and progress; atomic instruction tests integrated into architectural/differential runs |
| F — FPGA M1 | Board wrapper/constraints/boot image; repeatable firmware demo; full applicable regressions pass; resource and timing reports recorded against the chosen board clock |

A gate is not passed merely because a demo prints output. Record exact test versions, commands, seeds, pass/fail/skip results and known limitations. Formal proof is not claimed or required for M1; assertions still run in simulation.

## 11. Implementation handoff

### 11.1 Recommended coding order

1. Freeze this contract; create platform constants, decoder operation types, bus/event interfaces and a simulation harness.
2. Implement register file, immediate generation, ALU, PC/FSM and basic RV32I retirement.
3. Implement LSU, PMA preflight, delayed memory completions and precise fault paths.
4. Implement the complete CSR/trap bank, then counter timing and MRET.
5. Connect the timer/software/external interrupt boundary and UART.
6. Add LR/SC state and AMO sequencing without changing the bus/commit rules.
7. Integrate architectural/differential regressions and perform the FPGA handoff.

Tests and synthesis begin alongside their corresponding blocks, not after this sequence. The ordering is a dependency guide, not permission to defer all verification to step 7.

### 11.2 Remaining nonarchitectural selections

Before FPGA gate F, select the board/device, clock frequency, reset/pin constraints, clock source, vendor RAM initialization flow and external-interrupt source. Adjust RAM size and UART divider only through the shared platform configuration and regenerate matching firmware/tests.

Before gate A acceptance, lock exact tool revisions and the reference/test-suite configuration. These are reproducibility tasks, not unresolved instruction semantics.

Changes to ISA, privilege modes, MMIO semantics, transaction completion, atomic external-master assumptions or CSR behavior require a contract revision and corresponding test updates. Pipelining, caches, DMA, debug and additional extensions are separate milestones.

## 12. Pinned technical references

The design checks used the following primary sources at the selected release. Requirement wording takes precedence over paraphrases; KV32-specific choices above remain explicit.

- Ratified release: https://github.com/riscv/riscv-isa-manual/releases/tag/20250508
- RV32I: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/rv32.adoc
- Instruction encodings: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/rv-32-64g.adoc
- A 2.1: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/a-st-ext.adoc
- Zicsr: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/zicsr.adoc
- Machine ISA: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/machine.adoc
- CSR conventions: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/priv-csrs.adoc
- Counter extension boundary: https://raw.githubusercontent.com/riscv/riscv-isa-manual/20250508/src/counters.adoc

**Completion boundary:** this document defines the contracts and acceptance criteria. It does not itself constitute evidence of RTL correctness, synthesis or FPGA results; such claims must cite recorded regression, synthesis or board results.
