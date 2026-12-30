# KV32 — Milestone 2 Design Specification

**状态：讨论稿，尚未冻结，不是 RTL 实现或验证完成的声明。**

M2 的目标是把 M1 的单指令、多周期全局 FSM 改为能重叠取指、执行和提交的顺序流水线。首先保证指令执行结果、访存副作用和精确 Trap 正确，再评估吞吐量。当前没有确定 IPC 或 Fmax 目标。

本文以 [KV32-M1-Design-Spec.md](KV32-M1-Design-Spec.md) 为对照。下文的“M1 §”均指该文件。本文不修改 M1 契约。

| 标记 | 含义 |
|---|---|
| **已确定** | M2 第一版采用的设计决定。具体 RTL 命名和状态编码仍可调整。 |
| **当前方向** | 讨论已形成的工作前提，后续设计据此展开，尚未整体定版。 |
| **候选** | 已讨论的具体实现或倾向，不是已作出的决定。 |
| **待定** | 仍需选择方案或补充时序、接口、异常行为。文末按编号跟踪。 |

文中的信号名、寄存器名和伪代码用于说明语义，不冻结 RTL 端口、位宽或模块层次。

## 1. 范围与整体结构

**当前方向**：单 hart、单发射、顺序执行和退休，三级弹性流水线（Elastic Pipeline）。沿用 M1 的 RV32IAC + Zicsr、M-mode、IALIGN=16、复位入口、软件 ABI 和平台行为作为兼容目标。不因流水线化引入新的 ISA 扩展。允许推测取指和可丢弃的计算，不允许推测执行有副作用的数据访问。

```text
                +----------- Commit redirect ----------------+
                |                                            |
                |     +--- EXU redirect ---+                 |
                v     v                    |                 |
             +----------+   IF/EX    +----------+   EX/CM   +------------+
             |   IFU    | ---------> |   EXU    | --------> |   Commit   |
             |          | <--------- |          | <-------- |  CSR / LSU |
             +----------+   ready    +----------+   ready   +------------+
                  |                    ^  GPR read             |    |
                  |                    +------ GPR <-----------+    |
                  |                                  writeback      |
                  +-- fetch req/rsp --+        +-- data req/rsp ----+
                                      v        v
                                   +--------------+
                                   | Mem Arbiter  |
                                   +--------------+
                                          |
                                    Native Memory
                                      RAM / MMIO
```

三级是职责划分，不是每级固定一个周期。模块可有局部 FSM；正常等待通过 `ready` 逐级反压，不要求全局控制器逐拍驱动每个模块。Commit 采用单槽、非流水化设计（D01）；IFU 采用两项指令 FIFO（§3.1），EXU 采用单槽输入寄存器和组合执行逻辑，无显式多状态 FSM（§5.1）。

| 模块 | 负责 | 不负责 |
|---|---|---|
| IFU | 维护取指位置、检查取指权限、访问内存、拼接半字、输出指令或取指异常、处理重定向 | 判断分支方向、追踪已交付指令是否退休、直接进入 Trap |
| EXU | 译码、读取操作数、运算、比较、计算地址和跳转目标、生成待提交操作或异常 | 直接写 GPR/CSR、发起不可撤销的数据访问 |
| Commit | 管理最老指令，决定退休或 Trap，授权 LSU，管理架构 PC、写回、CSR、中断、MRET 和事件输出 | 代替 IFU 管理旧取指事务 |
| LSU | 数据对齐和 PMA 检查、数据通道选择和扩展、Load/Store、LR/SC、AMO、返回结果或异常 | 推测访存、解释分支重定向 |
| Memory Arbiter | 仲裁、保存请求与来源、维护外部协议、路由响应、保证原子序列排他 | 理解 PC、指令类型或取消原因 |

RV32C 解压缩归 IFU，标准 32 位指令译码归 EXU。Commit 是独立流水级，拥有单槽输入寄存器和局部 FSM。LSU 和 CSR Bank 是由 Commit 调用的内部功能单元，不是额外的流水级。LSU 独立实例化为 `kv32_lsu`，内部管理访存状态机、AMO 运算和 Reservation（§4.3）。

### 1.1 跨模块复位与启动（D06，已确定）

沿用 M1 §2.2：`rst` 同步高有效，至少保持两个时钟上升沿。Core、Arbiter、Platform、RAM 控制逻辑和 MMIO 共同复位，不支持在事务进行中仅复位 Core。复位优先于 Redirect、正常握手、退休和 Trap 入口。

**复位控制状态和架构状态，不要求清零已失效的 Payload。** 有效位、计数或 FSM 必须阻止无效数据影响握手、控制决策、有效输出或架构副作用。复位后不得先读后写地使用失效数据。

| 模块 | 复位后的有效状态 | 无需复位的数据示例 |
|---|---|---|
| IFU | `IF_REQ`，`fetch_addr_q=RESET_PC`，FIFO 为空，清除半字有效位 | FIFO 内容、半字数据、旧请求地址 |
| EXU | `valid_q=0` | 指令 Payload |
| Commit | `CM_IDLE`，`arch_pc_q=RESET_PC`，无待处理 Trap | 指令和 Trap Payload |
| LSU | `LSU_IDLE`，Reservation 无效，释放原子锁 | 操作描述、AMO 旧值、Reservation 地址 |
| Arbiter / Platform | `ARB_IDLE`，清除在途事务及路由有效状态 | 请求、Owner 和无效路由数据 |
| RAM / MMIO | 清除 Pending；RAM 内容保留，不重装镜像；外设恢复 M1 复位值 | 未完成请求的数据字段 |
| GPR / CSR / Trace | GPR 全部清零，CSR 按 M1 §7 复位，`event_valid=0`、事件序号归零 | 无效事件 Payload |

复位有效期间，各模块驱动的握手 `valid`、`ready` 均为 0，PMA 查询、Redirect、原子锁和事件输出均无效。不进行普通写回、访存、退休或 Trap 入口。复位前的未完成事务不再等待响应，RAM 或桥接器必须阻止旧响应和延迟副作用跨越复位；没有事务 ID 时，仅靠 Platform 在空闲时屏蔽响应不足以识别迟到的旧响应。

释放后的首拍，Commit 在 `CM_IDLE` 检查中断边界，IFU 可并行从 `RESET_PC` 查询权限并申请首笔取指。其余模块从空闲状态按握手运行，不增加 Boot FSM 或 Start 信号。

## 2. 流水线握手与所有权

**当前方向**：IFU → EXU 和 EXU → Commit 使用 `valid / ready / payload`。区分三个问题：`fire` 决定指令何时转移，Flush 决定哪些指令失效，Redirect 决定从哪里重新取指。

- 在时钟上升沿采样有效的 `fire = valid && ready`。单独的 `ready=1` 不表示已经接收。
- 正常反压时，Source 保持 `valid` 和已经声明有效的 Payload 稳定。Source 不等对方拉高 `ready` 才声明数据有效。
- Flush 是对普通保持规则的显式例外。被冲刷的指令当拍不得交付，即使下游已准备好；只在时钟沿清空本级 `valid` 不足以阻止当拍错误握手。
- 先前已经握手的指令由接收方负责。上游不追踪其最终命运；重定向时，所有持有更年轻指令的级分别清除自己的有效状态。
- **已确定（D01）**：Commit 只在空闲的指令边界接收 EXU 输入。当前指令退休或处理异常的时钟沿不得接收下一条指令。该限制仅针对 EX/CM，不要求 IF/EX 也隔拍传输。
- `ex_cm_fire` 后由 Commit 负责把该指令处理到退休或同步异常；新到中断不抢占它。接收不等于授权实际访存，更不等于退休。

### 2.1 IF/EX Payload（D06，已确定）

第一版 `if_ex_t` 为 135 bit，不含通道的 `out_valid` 和 `out_ready`。以下为字段定义，物理排列和 RTL 命名可调整。

```systemverilog
typedef struct packed {
    logic        valid;
    logic [3:0]  cause;
    logic [31:0] tval;
} exception_t;

typedef struct packed {
    logic [31:0] pc;
    logic [31:0] inst;
    logic [31:0] raw_inst;
    logic        is_compressed;
    logic        inst_valid;
    exception_t  exception;
} if_ex_t;
```

`pc` 是指令起始地址。`inst` 是供 EXU 译码的标准 32 位指令，`raw_inst` 保留原始编码供 Trace 使用。压缩指令的原始半字零扩展，`is_compressed` 让 EXU 按原始长度计算顺序 PC 和链接地址，不必额外传递 `next_pc`。`cause` 只表示同步异常，Commit 将其扩展为 `mcause`；中断不通过此通道传递。

| 已交付的 Payload | `inst_valid` | `exception.valid` | 处理 |
|---|---:|---:|---|
| 正常指令 | 1 | 0 | EXU 译码 `inst` |
| 非法压缩编码或不支持的长指令前缀 | 1 | 1 | 保留首半字供 Trace，跳过普通译码 |
| 任一半字取指失败 | 0 | 1 | `raw_inst=0`，不能把已取到的部分描述成完整指令 |

`out_valid` 表示队首有可交付的 Payload，不由 `inst_valid` 决定。异常 Payload 也按顺序握手、反压和冲刷。

### 2.2 EX/CM Payload（D06，已确定）

EXU 将指令转换为 Commit 操作描述。Commit 不重新译码原始指令。初版按用途分列字段，不用联合体复用存储；以下为逻辑字段，枚举的物理编码和综合后的位宽不在此冻结。

```systemverilog
typedef enum logic [2:0] {
    CM_OP_NORMAL, CM_OP_LSU, CM_OP_CSR, CM_OP_MRET, CM_OP_FENCE
} commit_op_t;

typedef struct packed {
    pma_kind_t   kind;
    logic [31:0] addr, store_data;
    logic [1:0]  size;
    logic        is_unsigned;
    amo_op_t     amo_op;
    logic        aq, rl;
} lsu_desc_t;

typedef struct packed {
    logic [11:0] addr;
    csr_op_t     op;
    logic [31:0] src;
    logic        read_en, write_en;
} csr_desc_t;

typedef struct packed {
    logic [31:0] pc, next_pc, raw_inst;
    logic        inst_valid;
    commit_op_t  op;
    logic        rd_write;
    logic [4:0]  rd_addr;
    logic [31:0] rd_data;
    lsu_desc_t   lsu;
    csr_desc_t   csr;
    exception_t  exception;
    logic [4:0]  rs1_addr, rs2_addr;
    logic [31:0] rs1_data, rs2_data;
} ex_cm_t;
```

| `op` | EXU 交付的内容 | Commit 动作 |
|---|---|---|
| `CM_OP_NORMAL` | ALU、LUI、AUIPC 的结果；Branch、JAL、JALR 的实际下一 PC 和必要的链接地址；WFI、HINT 的正常退休信息 | 使用 `next_pc`，按需写回 `rd_data`，不重复跳转 |
| `CM_OP_LSU` | Load、Store、LR、SC 或 AMO 的操作描述及顺序下一 PC | 授权 LSU，成功时按需写回 LSU 结果 |
| `CM_OP_CSR` | §5.4 的 CSR 地址、操作、源值、读写意图及顺序下一 PC | 完成访问检查和读改写，按需写回旧 CSR 值 |
| `CM_OP_MRET` | 返回操作，不读取 `mepc` | 按 §5.4.3 恢复状态和 PC，忽略 EXU 的 `next_pc` |
| `CM_OP_FENCE` | FENCE 类操作及顺序下一 PC | 在 Commit 直接退休，不启动 LSU，不排空无副作用的推测取指（§4.3.6） |

`exception.valid` 优先于任何 `op`，不另设异常操作码。异常时不执行普通操作，不使用 `next_pc` 更新架构 PC。`rd_write` 只是成功时的写回意图；实际写回还须正常退休且 `rd_addr != 0`。丢弃目的寄存器结果不取消访存、CSR 或原子操作。

`raw_inst`、`inst_valid` 和实际消费的源寄存器地址及数据用于 M1 §10.1 的 Trace。未用的源地址和数据置零；CSR 立即数不算 GPR 读取。仅供 Trace 使用的字段可沿用 `TRACE_EN` 优化。

## 3. IFU 与控制流

### 3.1 IFU 初版（D06，已确定）

`kv32_ifu` 在复位释放后从 `RESET_PC` 自主顺序取指。数据路径为：半字取指 → 选择数据通道 → 拼接或 RV32C 解压 → 两项指令 FIFO → EXU。除了 `clk/rst`，只有以下四组接口，不另设 Flush、Pause 或全局忙信号。

| 接口 | 约定 |
|---|---|
| Redirect | 输入 `redirect_valid`、`redirect_pc`，行为见 §3.3 |
| PMA | 输出 `pma_valid` 和半字 `FETCH` 查询，输入 `pma_allow`；每个半字单独检查，使用独立的取指 PMA 实例（§4.3.3） |
| Arbiter | `req_valid/ready/req`、`rsp_valid/ready/rsp`，单笔在途，支持 D05 同拍收发 |
| EXU | `out_valid/out_ready/out_payload`，队首按 §2.1 交付 |

#### 3.1.1 地址与半字拼接

- `fetch_addr_q` 是下一笔半字请求的地址。复位设为 `RESET_PC`，Redirect 装入最新目标，否则仅在 IFU → Arbiter 的 `req_fire` 时加 2；不因 FIFO 出队而改变。取指地址始终半字对齐。
- `req_addr_q` 在 `req_fire` 时保存实际被接受的地址。同拍收发时，先用沿前 `req_addr_q[1]` 选择当前响应的高半字（1）或低半字（0），再在沿上记录新地址。不使用未请求的相邻数据。
- `half_valid_q` 和 `half_data_q[15:0]` 保存待拼接的低半字。当前半字地址为 `a` 时，指令起始 PC 为 `half_valid_q ? a-2 : a`。响应使用 `req_addr_q`，尚未发出的 PMA 故障使用 `fetch_addr_q`。

仅对未被冲刷且无访问错误的响应按下表处理，优先判断是否在等第二半字。`h` 表示本次返回的半字。

| 条件 | 动作 |
|---|---|
| `half_valid_q=1` | 拼为 `{h, half_data_q}`，作为完整 32 位指令入队，清除拼接标志；不按高半字重新判断长度 |
| 首半字 `h[1:0] != 2'b11` | 复用 [kv32_compressed](rtl/kv32_compressed.sv) 组合解压；合法时送扩展结果，非法时入队异常 2 |
| 首半字低两位为 `11` 且 `h[4:2] != 3'b111` | 保存低半字，不入队，下一次读取高半字；允许跨 32 位字边界 |
| 首半字 `h[4:0] == 5'b11111` | 不支持的长指令，入队异常 2，不再请求下一半字 |

非法压缩编码和不支持的长度均置 `tval=0`。标准 32 位指令是否合法由 EXU 判断。任一半字 PMA 拒绝或响应报错都生成异常 1，`pc` 为指令起始地址，`tval` 为故障半字地址。PMA 拒绝时不发请求，尤其不允许推测读取 MMIO。异常仅随 FIFO 交付，不由 IFU 直接进入 Trap。

#### 3.1.2 输出 FIFO 与容量预留

FIFO 深度为 2，每项保存一个 `if_ex_t`，不做空队列旁路。每拍最多入队一项、出队一项，支持同拍入队和出队。正常反压期间队首保持稳定。非复位时 `out_valid = (fifo_count_q != 0) && !redirect_valid`，`out_valid && out_ready` 才出队。

为每笔正常在途请求预留一项，即 `FIFO 已用项数 + 正常在途请求数 ≤ 2`。拼接中的低半字另存，不占 FIFO 项。收到响应时先计入实际入队和出队，只有 `fifo_count_q + push - pop < 2` 才可为新请求预留容量。实现可保守地不利用当拍出队释放的空间。**当前响应的接收绝不能依赖 EXU 就绪或下一请求获准。**

#### 3.1.3 四状态 Fetch FSM

复位清空 FIFO 和拼接状态，进入 `IF_REQ`。除复位外，仅 `IF_WAIT`、`IF_DRAIN` 持续置 `rsp_ready=1`。下表描述无 Redirect 的正常路径；Redirect 优先规则见 §3.3。

| 状态 | 行为与转换 |
|---|---|
| `IF_REQ` | 无容量时等待。有容量时检查 PMA；拒绝则入队一条异常后转 `IF_FAULT`。允许则申请请求，握手转 `IF_WAIT`，未获准时保持待请求地址 |
| `IF_WAIT` | 等待响应。当前响应报错或识别出 IFU 异常时只入队一次异常，清除部分指令，禁止续发并转 `IF_FAULT`。正常时处理半字，若同拍下一请求握手则保持 `IF_WAIT`，否则转 `IF_REQ` |
| `IF_DRAIN` | 不发新请求，消费并丢弃旧数据及错误，不拼接、不入队；响应握手后转 `IF_REQ` |
| `IF_FAULT` | 停止新取指，仍按顺序向 EXU 输出 FIFO 中的较老指令和异常。队列排空后也不重复生成异常，等待 Redirect |

同拍续发须满足当前响应正常、无 Redirect、有预留空间且下一地址 PMA 允许。下一地址若被拒绝，当拍只处理当前响应，不续发；回到 `IF_REQ` 后再按更新后的拼接状态和可用容量生成故障。若 LSU 赢得仲裁，IFU 仍接收当前响应，在 `IF_REQ` 重试尚未被接受的下一地址。

### 3.2 Redirect 来源及作用范围

**已确定（D03、D04）**：同步异常和中断由 Commit 统一进入 Trap，MRET 由 Commit 在退休时恢复执行。两类事件均冲刷 EXU 并重定向 IFU，目标分别为 `mtvec.BASE` 和 `mepc`。

**已确定（D06，EXU 侧）**：默认顺序取指，条件分支按 Not Taken 处理。JAL、JALR 和成立的条件分支仅在 EXU 成功交付给 Commit 时重定向一次。第一版不引入 BTB、RAS 或动态预测表。

| 事件 | Redirect 来源 | IFU 旧路径 | EXU 当前指令 |
|---|---|---|---|
| Branch Not Taken | 无 | 保留 | 正常交付 |
| JAL、JALR、Branch Taken | EXU | 冲刷 | 跳转指令本身交付 Commit，不冲刷自身 |
| 同步异常、Interrupt、MRET | Commit | 冲刷 | 冲刷，不得交付 |

优先级：复位 > Commit Redirect > EXU Redirect > 正常顺序推进。对于普通跳转，只有当 EXU 当前指令无异常且实际完成 `ex_cm_fire`，才允许产生一次 Redirect。Commit 反压期间不重复发出。若更老指令发生异常，则阻止年轻跳转交付，而不只是覆盖它的目标地址。

以下为非复位时的逻辑关系。`changes_path` 表示 JAL、JALR 或成立的条件分支，不包括 MRET。

```text
ex_redirect = ex_cm_fire && changes_path && !ex_exception && !cm_redirect
redirect    = cm_redirect || ex_redirect
redirect_pc = cm_redirect ? cm_target : ex_target
kill_if     = redirect
kill_ex     = cm_redirect
```

`ex_cm_fire` 本身必须已排除 Commit 冲刷。`kill_if` 阻止 EXU 同拍接收错误路径指令，不得反向取消跳转自身。不得形成 `fire → redirect → 同一 fire` 的组合环。

跳转语义沿用 M1 §5.6：JALR 清除目标 bit 0，链接地址按原始指令长度计算。跳向对齐但不可执行的地址时，跳转本身仍可退休并写链接寄存器；目标取指失败是后续独立事件。

### 3.3 IFU 收到 Redirect 时丢弃什么

**已确定（D06，IFU 侧）**：优先级为复位 > Redirect > 正常状态转换。Redirect 当拍屏蔽 `out_valid` 和 `req_valid`，不在当拍发出目标请求；保留 `rsp_ready` 的状态语义。沿上装入最新目标、清空整个 FIFO 和部分指令。重定向隐含本地 Flush，不要求 IFU 识别分支、异常或中断。

| 发生 Redirect 时的状态 | 处理方式 |
|---|---|
| IF/EX 输出等待接收，或本拍原本可握手 | 屏蔽本拍旧输出并清除有效位，Payload 存储位无需清零 |
| 更早的时钟沿已完成 IF/EX 握手 | IFU 不再处理，由当前持有者按冲刷范围处理 |
| 已保存部分指令 | 清除拼接有效状态，不与新路径半字混用 |
| IFU → Arbiter 尚未握手 | 按 §4.1 的内部协议撤回旧请求；重定向当拍也阻止旧请求握手 |
| Arbiter 已接收，外部请求尚未握手 | Arbiter 保持并完成请求；IFU 等待并丢弃响应 |
| 外部已接受请求，响应未到 | 保持接收能力，标记旧响应无效 |
| 旧响应与 Redirect 同拍握手 | 正常接收，丢弃数据和错误，不更新指令输出或拼接状态 |
| 排空旧事务期间再次 Redirect | 保存最新目标，不解除旧事务的丢弃标记，不必先访问中间目标 |

`IF_DRAIN` 本身标记唯一过期事务，不另设 `discard_q`。若 Redirect 到来时处于 `IF_WAIT` 或 `IF_DRAIN` 且旧响应未握手，则进入或保持 `IF_DRAIN`；若旧响应同拍完成，则丢弃后直接转 `IF_REQ`。从 `IF_REQ` 或 `IF_FAULT` 收到 Redirect 一律转 `IF_REQ`。

## 4. Memory Interface 与仲裁

### 4.1 区分两次请求握手

**已确定（D05 请求侧）**：IFU 和 LSU 共用握手前可撤回的内部协议。Arbiter 在请求通路加入一级 Request Register，不采用组合直通。对外保留 M1 §4 的 Native Memory 协议。

| 接口 | 本接口 `req_fire` 前 | 本接口 `req_fire` 后 |
|---|---|---|
| IFU → Arbiter | 可因 Redirect 撤回 | 不取消；可丢弃返回内容 |
| LSU → Arbiter | 协议允许撤回，但 LSU 一旦获准发起就保持请求 | 不取消；消费成功或错误结果 |
| Arbiter → Memory | 一经呈现，`req_valid` 和全部请求字段保持到接受 | 不取消、不重放，等待唯一响应 |

内部 `req_fire` 是撤回权的分界。Arbiter 在该沿锁存选中请求的全部字段和来源（Owner），最早下一拍才向 Memory 呈现该请求。即使外部 `req_ready=0`，上游也已可释放原 Payload。Arbiter 从寄存器驱动外部请求，保持 `req_valid` 和全部字段稳定直至外部 `req_fire`。此时若 IFU 收到 Redirect，只能作废返回结果，不能改写或取消已交付的请求。

外部继续全局最多一笔未完成事务，无 ID、无 posted write。除共同复位外，每笔已接受请求恰有一个响应，响应在反压时保持稳定。外部请求接受后最早下一拍才能接受响应，响应握手沿不接受下一笔**外部**请求。

**已确定（D05 响应侧，方案 B）**：旧响应完成握手的同一时钟沿，Arbiter 可以接收下一笔**内部**请求。响应按沿前的 Owner 直接路由，不增加响应寄存器；新请求及其 Owner 在该沿锁存，最早下一拍才对外发出。只有一个事务槽，不额外排队。此规则不改变 D01 的 Commit 接收与退休分拍约束。

### 4.2 仲裁与前进性

#### 4.2.1 仲裁、响应路由与 Owner 切换

Arbiter 仅在空闲或本拍完成响应握手时仲裁。LSU 固定优先，不抢占已接手的 IFU 请求。LSU 的原子锁只阻止接收新的 IFU 请求，包括响应完成当拍的换入，不阻塞在途事务或响应。锁覆盖 AMO 读请求至最终响应握手沿，详见 §4.3.5。

| 当前状态 | 本拍动作 | 握手后的状态 |
|---|---|---|
| `ARB_IDLE` | 最多接收一笔内部请求，锁存请求和 Owner | 接收后进入 `ARB_REQ`，否则保持 |
| `ARB_REQ` | 保持外部请求稳定，不接受新内部请求 | 外部 `req_fire` 后进入 `ARB_WAIT`，否则保持 |
| `ARB_WAIT` | 仅原 Owner 收到有效响应，外部 `rsp_ready` 取自原 Owner | 无 `rsp_fire` 则保持；有响应握手且接收新请求则直接进入 `ARB_REQ`，否则在响应完成后释放槽位并回到 `ARB_IDLE` |

非复位时的逻辑关系如下，`mem_rsp_fire` 指外部响应与原 Owner 在同一沿完成握手，包含错误响应。仅有 `rsp_valid` 不足以释放槽位。

```text
can_accept    = (state == ARB_IDLE) || ((state == ARB_WAIT) && mem_rsp_fire)
lsu_req_ready = can_accept
ifu_req_ready = can_accept && !lsu_req_valid && !lsu_lock
```

例如 IFU 的请求 A 已在等待响应，LSU 同时提出请求 B：

| 周期 | 外部 Memory | 内部 IFU / LSU | 周期末动作 |
|---|---|---|---|
| N | 返回 A | IFU 接收 A；LSU 的 B 获准 | 按旧 Owner 完成 A，锁存 B，Owner 切换为 LSU |
| N+1 | 最早此拍接受 B | 不再接受新请求 | 若外部握手，进入等待 B 响应的状态 |

同一 Master 也可连续使用该接口。若没有下一笔请求，当前响应照常完成，不等待凑齐一对收发。

#### 4.2.2 Master 的接收保证

- IFU 和 LSU 可以但不必同拍收发。发起请求前必须为其响应预留容量；同拍换入时须计入当前响应占用的空间。等待响应期间保持 `rsp_ready`，不得依赖下一笔 `req_ready`、下一笔仲裁结果或 EXU 是否 Ready。新请求的 `valid` 不依赖自身的 `ready`。
- 顺序半字取指可提前按当前半字地址 `+2` 准备下一地址，不等同于指令 PC 固定加 2。仅在路径有效、权限允许且有响应空间时才可续发。若本拍 IFU 输掉仲裁，仍须接收当前响应；后续按需要重新申请，不得把未握手请求记为已发出。
- Redirect 与旧响应同拍时，IFU 接收并丢弃旧响应（包括错误），屏蔽旧路径的下一笔请求。LSU 仍可在该沿接手空出的槽位。IFU 按 §3.1.2 管理 FIFO 容量。

上述约束防止形成循环等待：Commit 等 LSU，LSU 等 Arbiter，Arbiter 等 IFU 接响应，IFU 等 EXU 腾空，EXU 又等 Commit。平台最终响应仍是前进性的前提，M1 不提供超时取消。

### 4.3 LSU、原子操作与顺序性

**已确定（D06、D07 初版）**：`kv32_lsu` 是 Commit 调用的独立单槽访存单元。只执行已授权的操作，不接收 Flush、Redirect 或中断输入。除共同复位外，每个命令只返回一次成功结果或同步异常；成功 Store/AMO 不得重放。

#### 4.3.1 命令、寄存器与结果

- `cmd_fire` 时将 §2.2 的 `lsu_desc_t` 锁存到 `op_q`，后续不依赖 Commit 继续驱动原命令。另存 `state_q`、Reservation 的有效位和字地址，以及 AMO 读回的 32 位 `amo_old_q`。
- 根据稳定的 `op_q`、当前请求状态和必要的 `amo_old_q` 组合生成 `mem_req_t`。请求受阻时保持状态和全部请求字段，不重复判断 SC。Arbiter 负责对外锁存请求，LSU 不再增加请求寄存器。
- 返回接口遵循 §5.2.2–5.2.3。Commit 在非复位时始终就绪，因此无需额外的结果寄存器或完成状态。若以后允许结果反压，须重新设计结果保存和退休时序，不能直接把反压传给内存响应端。

```systemverilog
typedef struct packed {
    logic [3:0]  rmask, wmask;
    logic [31:0] rdata, wdata;
} mem_effect_t;

typedef struct packed {
    logic [31:0] data;
    exception_t  exception;
    mem_effect_t mem;
} lsu_result_t;
```

初版逻辑宽度为 141 bit（32 + 37 + 72）。`data` 是目的寄存器结果，Store 或异常时为零。`mem` 按原总线字节通道位置表示成功的架构访存效果，不是扩展后的 GPR 值。M2 的 `rdata` 和 `wdata` 未选通字节必须为零；掩码为零时对应数据全零。这只约束效果描述和 Trace，不改变物理总线数据。地址、操作种类、PC 和 `rd` 已在 Commit 保存，无需返回。

| 最终结果 | `data` | 成功访存掩码及数据 |
|---|---|---|
| Load / LR | 扩展后的值 / 原字 | 有效读通道及对应读数据 |
| Store / SC 写成功 | 0 | 有效写通道及按通道移位的写数据 |
| SC 不匹配 | 1 | 读写掩码均为零，无总线事务 |
| AMO 写成功 | 原字 | 读写掩码均为 `1111`，分别报告原字和新字 |
| 同步异常 | 0 | 读写掩码均为零，包括 AMO 已读但写失败的情况 |

#### 4.3.2 六状态 FSM

复位回到 `LSU_IDLE`，清除 Reservation 并禁止握手。仅在两个等待状态持续置 `rsp_ready=1`；只有请求状态驱动 `req_valid`。下表“返回”均指当拍完成 `result_fire`，不再增加结果周期。

| 状态 | 行为与转换 |
|---|---|
| `LSU_IDLE` | 空闲可接令；`cmd_fire` 锁存操作，转 `LSU_CHECK` |
| `LSU_CHECK` | 单独一拍检查对齐、PMA，再判断 SC。失败返回异常；SC 不匹配返回 1。以上均不发请求并回空闲。其余转 `LSU_REQ` |
| `LSU_REQ` | 发起普通读写、LR 读、已匹配 SC 写或 AMO 读；内部 `req_fire` 后转 `LSU_WAIT`，否则保持 |
| `LSU_WAIT` | 等待 `rsp_fire`。错误则返回异常并回空闲；非 AMO 成功则返回结果并回空闲。AMO 读成功仅保存原字，转 `LSU_AMO_WR_REQ`，不返回结果 |
| `LSU_AMO_WR_REQ` | 组合计算并申请写入新字；内部 `req_fire` 后转 `LSU_AMO_WR_WAIT`，否则保持 |
| `LSU_AMO_WR_WAIT` | 等待 `rsp_fire`；成功返回旧字，失败返回异常，均回空闲 |

#### 4.3.3 对齐、PMA 与数据通道

Platform 使用两个配置相同的 `kv32_pma` 组合实例，Core 分别暴露 IFU 和 LSU 查询端口，不仲裁、不等待。LSU 在 `LSU_CHECK` 以原始有效地址、宽度和访问种类查询整个传输范围。AMO 在读前同时确认可读、可写及 AMO 能力。LR/SC 和 AMO 仅支持 RAM 中对齐的 32 位字。

异常顺序为对齐错误优先于 PMA 拒绝，两者都先于 SC 匹配判断。Load/LR 的非对齐及访问错误原因分别为 4、5；Store/SC/AMO 分别为 6、7，包括 AMO 读失败。`tval` 取原始有效地址。任何本地检查失败都不得发出总线请求。

沿用 M1 §4.3：字节任意地址，半字和字分别按 2 和 4 字节对齐，不拆分非对齐访问。保留原始字节地址，令 `lane = addr[1:0]`。写掩码分别用 `0001`、`0011`、`1111` 左移 `lane`，写数据左移 `8 × lane` 位。读数据先右移相同位数，再按宽度和有无符号扩展；字访问使用完整 32 位。

#### 4.3.4 LR/SC 与 Reservation

LSU 保存 `{reservation_valid_q, reservation_addr_q[29:0]}`，按 `addr[31:2]` 匹配一个 4 字节字。LR 和 SC 之间不锁总线。

- LR 成功返回并退休的同一沿建立或替换 Reservation，`rd=x0` 也不例外。
- SC 通过对齐和 PMA 检查后，在 `LSU_CHECK` 用清除前的 Reservation 判断一次，无论匹配与否都消耗它。不匹配时正常退休并返回 1；匹配后进入请求状态，不因反压重新检查。写成功返回 0，写错误报告异常而不是返回 1。
- 重叠的 SB、SH、SW 或 AMO 写成功时清除 Reservation，即使写入相同值。非重叠写、普通 Load、取指、普通跳转和等待保持 Reservation。
- Commit 仅在同步异常入口、中断入口或 MRET 退休时驱动 `reservation_clear`。复位由 LSU 本地清除。普通 Redirect 不能直接作为清除条件。

#### 4.3.5 AMO 运算与排他

LSU 内置独立的组合 AMO ALU，不占用 EXU。按 M1 §9.1 实现 SWAP、ADD、XOR、AND、OR、有符号 MIN/MAX 和无符号 MINU/MAXU。以 `amo_old_q` 和 `op_q.store_data` 计算新字，不另设计算状态；旧字保留到最终写响应。读失败禁止写，写失败禁止目的寄存器写回。

仅 AMO 在 `LSU_REQ`、`LSU_WAIT`、`LSU_AMO_WR_REQ`、`LSU_AMO_WR_WAIT` 四个状态置 `atomic_lock=1`，由状态和操作种类组合产生。锁不抢占已接受的 IFU 事务，但阻止 Arbiter 接受新 IFU 请求，尤其覆盖读响应同拍换入窗口。最终写响应或任一错误响应握手当拍仍持锁，回空闲后释放；复位撤锁。检查失败不取锁。此机制依赖 M1 的无其他 RAM Master 前提。

#### 4.3.6 排序与 FENCE

所有合法 `aq/rl` 组合均接受，保留描述字段，架构数据访问和 MMIO 统一严格按程序顺序完成，不按位组合另走优化路径。推测取指只能读取允许执行且无副作用的区域，不能插入 AMO 两阶段之间。

在单槽 Commit、无缓存写队列、无 posted write 且前序数据访问已完成的前提下，合法 FENCE 在 Commit 直接退休。不启动 LSU、不等推测取指排空、不冲刷 FIFO、不清除 Reservation。仍不支持 Zifencei，`FENCE.I` 非法，不承诺自修改代码一致性。

#### 4.3.7 本地 RAM 写入与复位边界（D07，已确定，方案 B）

M2 本地 FPGA RAM 沿用 M1 §4.2 规则 7 的完成语义，与 [仿真 RAM 模型](sim/main.cpp#L651) 和 [MMIO 写入](rtl/kv32_mmio.sv#L129) 对齐。以下 `req_fire`、`rsp_fire` 均指 RAM 端握手，不是 LSU 向 Arbiter 交付请求的时刻。

- 写请求在 `req_fire` 沿只锁存写标志、地址、写数据和字节使能，此时不得修改 RAM 阵列。响应受阻时保留待写信息，不得提前或重复写入。
- 仅当 `!rst && pending_write && rsp_valid && rsp_ready && !rsp_error` 时，在该上升沿按锁存的字节使能写入一次。Store、匹配的 SC 和 AMO 的最终写入与成功退休同沿，不额外插入写入周期。错误响应不修改任何字节。
- 请求已接受但尚未成功响应时若发生共同复位，清除 Pending 并保留旧内存值。即使该沿原本可完成响应，也以复位优先。复位前已成功响应的写入保留，不清空、不回滚。

**实现与验证边界**：[FPGA RAM](rtl/kv32_ram.sv) 的写使能来自成功响应握手；[RAM bench](sim/kv32_ram_tb.sv) 覆盖字节使能和共同复位取消。DE25-Nano 仅接受默认 128 KiB 布局；本地 RAM 以基址相对索引并检查全跨度，板级 `tohost` 灯只在合格整字写的成功响应沿更新。Fabric 独立验证总线上可见的读、写、取指属性；总线不携带 LR/SC/AMO 类型，这些操作特有的权限仍由 LSU/PMA 前置检查保证。外部桥接器需另行满足共同复位契约，不假设任意外设都支持回滚。通用综合与 RTL 仿真不验证 Agilex 5 的 M20K 映射、配置后上电行为、I/O、电气及时序；实机签核仍需独立证据。

## 5. EXU、Commit 与精确状态

### 5.1 EXU 初版与操作数生命周期

#### 5.1.1 单槽执行与握手（D06，已确定）

`kv32_exu` 只保存 `valid_q` 和一份 135 bit 的 `if_ex_t payload_q`。不设显式多状态 FSM、操作数寄存器或额外输出槽。输入与输出分别为 IF/EX 和 EX/CM 的 `valid/ready/payload`，另接 GPR 两个组合读端口、`operands_ready`、Commit 的 `flush`，输出普通跳转的 Redirect 有效信号和目标。EXU 不直接连接内存、PMA、CSR Bank 或中断输入。

```text
ex_cm_valid = !rst && valid_q && operands_ready && !flush
ex_cm_fire  = ex_cm_valid && ex_cm_ready
if_ex_ready = !rst && !flush && !ex_redirect && (!valid_q || ex_cm_fire)
if_ex_fire  = if_ex_valid && if_ex_ready
```

`flush` 只来自 Commit（§3.2）。复位或 Flush 清除 `valid_q` 并禁止当拍两端握手。否则按以下优先级更新：

1. `if_ex_fire`：锁存新指令并置有效，包括交付旧指令同时换入下一条的情况。
2. 只有 `ex_cm_fire`：清除有效位。自身跳转时属于此情况，跳转正常交付，但不接收错误路径指令。
3. 均未握手：保持。空槽不做组合旁路；槽满且未交付时不能覆盖。

`operands_ready` 表示没有更老指令尚待写回，第一版由 Commit 空闲状态给出，所有指令统一使用。`ex_cm_ready` 另行表达接收资格，须考虑优先中断。若 `ex_cm_valid` 已声明但交付受阻，Commit 必须保持操作数可靠直至交付或 Flush；若转入多拍 Trap 处理，不能仅通过撤销 `operands_ready` 使有效输出无故消失。

#### 5.1.2 组合执行与异常优先级

- 依据 M1 §6 和 §9 的合法编码表译码，生成操作、源寄存器使用标志、目的写回意图和立即数。GPR 可与译码并行读取。整数计算、比较、移位、地址生成及操作描述组装均为组合逻辑，物理加法器复用方式不作约束。
- `seq_pc = pc + (is_compressed ? 2 : 4)`。Branch/JAL 目标为 `pc + imm`，JALR 目标为 `(rs1_data + imm) & 0xFFFF_FFFE`。有符号与无符号分支分别比较；成立的分支和无条件跳转交付目标 `next_pc`，否则正常顺序指令交付 `seq_pc`。JAL/JALR 写回数据是 `seq_pc`。
- Load/Store 地址为 `rs1_data + imm`，原子操作地址为 `rs1_data`。EXU 交付未做通道移位的 `rs2_data`、宽度、加载扩展方式及必要的原子操作信息。对齐、PMA、数据通道、Reservation、实际总线请求与响应由 LSU 处理。
- IFU 已携带的异常优先，原样透传，不按 `inst` 产生新的异常或操作。其次检查非法编码（原因 2），再按合法编码处理 ECALL、EBREAK（原因 11、3）；这些 EXU 异常的 `tval=0`。异常禁止普通写回意图、LSU/CSR 操作和 EXU Redirect。CSR 地址及权限仍由 CSR Bank 检查。

#### 5.1.3 GPR 数据相关

**已确定（D02）**：M2 第一版利用 D01 的接收间隔解决 GPR 写后读（RAW）依赖。不实现 Commit → EXU 前递，也不比较较老指令的 `rd` 与年轻指令的 `rs1/rs2` 来决定是否等待。即使两条指令互不依赖，也采用相同的等待规则。

- EXU 保存指令及其源寄存器信息，不在 IF/EX 接收沿把可能过期的 GPR 值锁定为最终操作数。GPR 组合读，在成功退休的时钟沿写入，`x0` 始终为零。
- Commit 忙时，EXU 可以持有下一条指令，但不声明执行结果有效。较老指令退休后，EXU 从已更新的 GPR 读取并计算，不依赖同沿读写返回新值，也不直接消费 Memory Response。
- EXU 内部指令有效与 EX/CM 输出有效是两个条件。操作数就绪取决于较老指令是否已完成，不以 `ex_cm_ready` 代替。输出一旦有效，正常反压期间仍须保持稳定，直到交付或被冲刷。

例如 `lw x1, 0(x2)` 后紧跟 `add x3, x1, x4`：ADD 可在 EXU 等待。若 LW 在第 N 拍末退休写入 `x1`，ADD 最早在第 N+1 拍使用新值并交付；若 LW 报错，ADD 被冲刷。Branch、JALR、Store 地址和写数据也遵循此规则。

### 5.2 Commit 的结构、接收与退休

**已确定（D06，Commit 结构）**：`kv32_commit` 在 `ex_cm_fire` 时将 `ex_cm_t` 锁存到单槽输入寄存器。此后由局部 FSM 根据已锁存的操作描述推进，不再依赖 EXU 保持原输入。处理期间该指令占用槽位，直到退休或完成同步异常处理。

- 普通指令使用 EXU 已计算的结果和 `next_pc`。访存指令由 Commit 授权 LSU 执行，等待其返回结果或异常；一次指令交付只能启动一次 LSU 操作，即使该操作包含多笔总线事务。
- CSR 访问、Trap 和 MRET 调用 CSR Bank，沿用 §5.4 的组合查询和时钟沿更新规则。LSU 与 CSR Bank 不要求采用相同的内部握手方式。
- Commit 统一决定写回、架构 PC 更新、退休或 Trap，并产生对应的架构事件。空闲时的中断入口不需要占用一条 EXU 指令。

**已确定（D01，方案 B）**：Commit 只有一个指令槽，不允许在退休当前指令的同一个时钟沿接收下一条 EXU 输入。即使本拍已知当前指令可以成功完成，也不提前拉高 `ex_cm_ready`。

1. **空闲**：`CM_IDLE` 兼作指令边界。先按已生效的架构状态检查中断，即使 EXU 暂无输入也要检查。存在应优先处理的中断时不接收新指令；否则通过 `ex_cm_fire` 接收一条。
2. **占用**：当前指令处理期间保持 `ex_cm_ready=0`，包括等待 LSU、成功退休或处理同步异常的周期。若发生异常，冲刷年轻指令，不允许年轻跳转交付或重定向。
3. **返回空闲**：退休或完成 Trap 处理后，最早在下一周期重新检查边界并接收指令。若 A 退休后中断已符合条件，B 即使是准备就绪的 Store 也不能进入 Commit 或发起访存。

以下为普通 ALU 指令在供给充足、无中断、无额外等待时的最短时序。表中状态为该周期开始时的状态，动作发生在周期末的上升沿。

| 周期 | Commit 状态 | `ex_cm_ready` | 接收 | 退休及写回 |
|---|---|---:|---|---|
| N | 空闲 | 1 | A | — |
| N+1 | 持有 A | 0 | — | A |
| N+2 | 空闲 | 1 | B（可使用 A 写回的值） | — |
| N+3 | 持有 B | 0 | — | B |

**已确定（D06，Commit FSM）**：第一版使用 `CM_IDLE`、`CM_EXEC`、`CM_LSU_WAIT`、`CM_TRAP` 四个状态。复位优先，回到 `CM_IDLE` 并禁止握手和架构事件。状态本身表达占用情况，不另设指令 `valid_q`。退休和写回是动作，不增加 `CM_RETIRE`、`CM_WRITEBACK`、`CM_CSR` 或 `CM_LSU_REQ` 状态。

| 当前状态 | 条件（同状态内按优先级排列） | 本拍动作 | 下一状态 |
|---|---|---|---|
| `CM_IDLE` | 中断符合条件 | 锁存中断信息，禁止接收 EXU，不提前冲刷 | `CM_TRAP` |
| `CM_IDLE` | 无符合条件的中断且 `ex_cm_fire` | 锁存 `ex_cm_t` | `CM_EXEC` |
| `CM_IDLE` | 其他 | 等待 | `CM_IDLE` |
| `CM_EXEC` | Payload 携带异常 | 锁存异常，禁止普通操作 | `CM_TRAP` |
| `CM_EXEC` | CSR 访问非法 | 锁存非法指令异常，禁止显式写回 | `CM_TRAP` |
| `CM_EXEC` | NORMAL、合法 CSR、FENCE 或 MRET | 按操作类型退休；仅 MRET 在此产生 Commit Redirect | `CM_IDLE` |
| `CM_EXEC` | LSU 操作 | 保持命令有效直到 `cmd_fire`，只启动一次 | 握手后 `CM_LSU_WAIT`，否则保持 |
| `CM_LSU_WAIT` | 无 `result_fire` | 等待，不重新发命令 | `CM_LSU_WAIT` |
| `CM_LSU_WAIT` | `result_fire` 且成功 | 按 §5.2.2 写回并退休 | `CM_IDLE` |
| `CM_LSU_WAIT` | `result_fire` 且异常 | 锁存 LSU 故障，不退休 | `CM_TRAP` |
| `CM_TRAP` | 无条件 | 按 §5.2.1 进入 Trap，冲刷并重定向 | `CM_IDLE` |

`trap_q` 保存中断标志、4 位原因码、32 位 `epc` 和 32 位 `tval`。中断入口不要求 `payload_q` 有效，不得把残留指令作为中断事件上报。LSU 结果直接使用，不额外锁存。实际状态编码由 RTL 选择。

#### 5.2.1 独立 Trap 状态（D06，已确定）

第一版保留独立的 `CM_TRAP`。同步异常和中断共用一个入口处理周期，将原因选择与架构状态更新分开；普通指令成功退休和 MRET 不经过该状态。

| 周期 | Commit 行为 | 周期末上升沿 |
|---|---|---|
| N：确定 Trap | 在 `CM_IDLE` 选中符合条件的中断，或在处理已接收指令时确认同步异常（含 LSU 错误）。禁止接收新指令，不退休 | 锁存 Trap 类型、原因、恢复地址及 `tval`，转入 `CM_TRAP`；此沿不执行 Trap 入口更新 |
| N+1：`CM_TRAP` | 使用锁存信息，保持 `ex_cm_ready=0`，冲刷 EXU 并将 IFU 重定向到 `mtvec.BASE` | 按 §5.3.2 更新 Trap CSR 和架构 PC，清除 Reservation，产生一次对应的架构事件，返回 `CM_IDLE` |

中断保存选择当拍的 `arch_pc_q`，同步异常保存故障指令起始 PC。进入 `CM_TRAP` 后不重新仲裁实时中断输入，也不依赖 LSU 继续保持错误响应。该状态不等待旧取指排空，复位优先。

#### 5.2.2 LSU 成功完成与退休同拍（D06，方案 A，已确定）

在需要总线访问的操作中，最后一笔成功响应握手（`rsp_fire && !rsp_error`）的上升沿就是该指令的退休沿。LSU 在沿前准备好结果，Commit 在该沿按需写回 GPR、更新架构 PC、按使能更新 `minstret` 并产生一次退休事件，不插入额外结果寄存周期或 `CM_RETIRE` 状态。按 D01，该沿不接收下一条 EXU 指令；下一拍回到 `CM_IDLE` 检查中断。

| 操作 | 退休时点与结果 |
|---|---|
| Load / LR | 读响应成功握手沿。Load 完成数据提取及符号或零扩展；LR 返回原字并建立 Reservation |
| Store / 匹配的 SC | 写响应成功握手沿。Store 不写 GPR，SC 返回 0 |
| AMO | 读响应成功仅保存原字，不退休。最终写响应成功握手沿退休，返回先前保存的原字 |
| Reservation 不匹配的合法 SC | 对齐和权限检查通过后无需总线请求，在 LSU 报告非异常完成的同一沿退休，返回 1 |

若任一阶段报告异常，则不退休、不写目的 GPR，按 §5.2.1 锁存故障信息并转入 `CM_TRAP`。对于本地 RAM，成功写响应、物理写入与指令退休按 §4.3.7 在同一沿完成。

#### 5.2.3 Commit ↔ LSU 接口（D06，已确定）

命令和结果各用一组 `valid/ready`，不另设 `start/done` 脉冲。第一版 Commit 对结果始终就绪（always ready），不对 LSU 施加结果反压。复位期间禁止握手。

| 通道 | `valid` 与 Payload 来源 | `ready` 来源与第一版行为 |
|---|---|---|
| 命令 Commit → LSU | Commit 提供 `cmd_valid` 和 `cmd_payload`（`lsu_desc_t`） | LSU 空闲时置 `cmd_ready=1`；处理当前命令期间不接收第二条 |
| 结果 LSU → Commit | LSU 提供 `result_valid` 和 `result_payload`（结果或同步异常） | Commit 在非复位期间保持 `result_ready=1`，与 EXU、IFU 及下一条命令无关 |

- `cmd_fire = cmd_valid && cmd_ready`：只在该沿启动一次操作。若未握手，Commit 保持命令有效且内容稳定；一旦握手，不再重复发出该命令。
- `result_fire = result_valid && result_ready`：除共同复位外，每个已接受的命令恰好返回一次最终结果。`result_ready` 常高不表示已有结果；LSU 不得无命令返回，也不得将 AMO 中间读响应当作最终结果。
- `result_fire` 时，正常结果按 §5.2.2 同沿退休，包括 SC 不匹配返回 1；异常结果不退休，按 §5.2.1 锁存故障并转入 `CM_TRAP`。不因保留 `ready` 信号而增加结果寄存周期。

#### 5.2.4 Commit 事件与跨级控制（D06，已确定）

下列关系仅描述非复位周期。`retire`、`exception_entry`、`interrupt_entry` 三者至多一个为真。

```text
operands_ready  = (state == CM_IDLE)
ex_cm_ready     = (state == CM_IDLE) && !irq_eligible
trap_entry      = (state == CM_TRAP)
exception_entry = trap_entry && !trap_q.is_interrupt
interrupt_entry = trap_entry &&  trap_q.is_interrupt
mret_retire     = retire && (payload_q.op == CM_OP_MRET)
cm_redirect     = trap_entry || mret_retire
flush_ex        = cm_redirect
```

中断选择当拍仅阻止 EXU 交付，不提前 Flush。下一拍 `CM_TRAP` 同时冲刷 EXU 并将 IFU 重定向到 `mtvec.BASE`。这时 `operands_ready` 的撤销伴随 Flush，符合 §5.1.1。MRET 在退休当拍重定向到 `mepc`。这两类 Commit Redirect 也驱动 `reservation_clear`；EXU 的普通跳转不清除 Reservation。

仅在正常退休、有写回意图且 `rd != 0` 时写 GPR，数据在 EXU 结果、LSU 结果和 CSR 旧值之间选择。显式 CSR 操作仅在合法 CSR 指令退休时提交。架构 PC 依 §5.3.1 更新。上述退休条件不用于门控已授权的 LSU 总线请求。

### 5.3 架构 PC、异常与中断

**已确定（D03，方案 B）**：Commit 独立维护架构 PC，统一处理精确异常和中断。中断只在 `CM_IDLE` 判断，优先于接收 EXU 输入，不等待旧路径的推测取指事务排空。

#### 5.3.1 架构 PC 与恢复地址

IFU 的 Fetch PC 决定从哪里取指；Commit 的 `arch_pc_q` 表示根据已完成的架构事件，下一条应执行的指令地址。每条在途指令携带自己的起始 PC。EXU 提前重定向只影响取指，不更新 `arch_pc_q`。

| 事件 | `arch_pc_q` 新值 | Trap 入口写入的 `mepc` |
|---|---|---|
| 复位 | `RESET_PC` | — |
| 顺序指令或未跳转分支退休 | 指令起始 PC 加原始长度（2 或 4） | — |
| 成立分支、JAL、JALR 退休 | 实际跳转目标 | — |
| MRET 退休 | `mepc` 指定的恢复地址 | — |
| 同步异常入口 | `mtvec.BASE` | 故障指令的起始 PC |
| 中断入口 | `mtvec.BASE` | 进入 Trap 前的 `arch_pc_q` |
| 其他情况，包括等待、接收指令和提前重定向 | 保持 | — |

例如 JAL 退休后立即响应中断，`mepc` 保存跳转目标，而非链接地址。即使 EXU 为空、IFU 正在拼接指令，也无需向它们查询恢复地址。

#### 5.3.2 精确异常与中断边界

- **同步异常**：IFU、EXU、LSU 或 Commit 均可发现异常。IFU/EXU 将故障 PC、`cause` 和 `tval` 随 Payload 传递；已有取指异常时不再按普通指令译码执行。LSU 将异常返回 Commit。只有 Commit 可以进入 Trap。被冲刷的异常不产生事件；故障指令不退休、不写目的 GPR，也不执行显式 CSR 写入。第二半字取指失败时按 §3.1 区分 `mepc` 与 `mtval`。
- **Commit 已接收指令**：先完成该指令或处理其同步异常，新到中断不得抢占。若 Load 失败且中断同时待处理，先进入 Load 异常；若成功退休，在下一次 `CM_IDLE` 重新判断中断资格。
- **Commit 空闲**：即使 EXU 为空，也按已生效的 `mstatus.MIE && ((mie & mip & 0x888) != 0)` 判断中断，优先级为外部 > 软件 > 定时器（M1 §8.1）。中断符合条件时阻止 `ex_cm_fire`，即使 EXU 已持有异常 Payload，也先处理中断。CSR 改写中断使能或 MRET 退休后，在接收下一条指令前按更新后的状态重新检查。
- **Trap 入口**：按 M1 §5.4 更新 `mepc`、`mcause`、`mtval` 和 `mstatus`，清除 Reservation；中断的 `mtval=0`。Commit 冲刷 EXU 并将 IFU 重定向到 `mtvec.BASE`。每次入口只产生一个对应的架构事件，不递增 `minstret`。

#### 5.3.3 未完成的推测取指

M2 将 M1 §10.3 的“有任何未完成请求时禁止进入中断”收窄为：**进入中断时不得有未完成的架构数据访存，也不得处于 AMO 读写序列中；允许仍有无副作用、结果可丢弃的旧取指事务。** 推测取指不得访问 MMIO 等有副作用的区域。

Commit 不以 IFU 空闲或总线空闲作为进入中断的条件。IFU 收到 Redirect 后按 §3.3 作废旧路径；已承诺的请求仍须按协议完成，旧响应的数据和错误一并丢弃，包括响应与 Redirect 同拍的情况。不得取消、重放或误用旧事务。

Trap 的架构状态更新不等旧取指返回，但外部仍是全局单 Outstanding。若旧事务占用总线，处理程序的首笔取指仍须等总线可用。

### 5.4 CSR、系统指令与事件

**已确定（D04）**：EXU 生成操作描述，不读写 CSR。CSR Bank 属于 Commit，负责访问检查、读取、修改、写入和中断资格计算。Commit 决定指令退休、GPR 写回和 Trap 入口。CSR 地址表、权限、写掩码及规范化规则沿用 M1 §6.3–6.4、§7。

#### 5.4.1 EXU 译码与读写意图

EXU 检查指令编码，向 Commit 交付 CSR 地址、操作（WRITE、SET、CLEAR）、32 位源值 `src`、独立的读写意图和目的寄存器 `rd`。寄存器形式使用写回前的 GPR 源值；立即数形式使用零扩展的 `uimm=inst[19:15]`。操作描述见 §2.2 的 `csr_desc_t`。

| 指令 | 读意图 | 写意图 | 写入候选值 |
|---|---|---|---|
| CSRRW / CSRRWI | `rd != x0` | 始终写 | `src` |
| CSRRS / CSRRC | 始终读 | 编码的 `rs1 != x0` | SET / CLEAR |
| CSRRSI / CSRRCI | 始终读 | `uimm != 0` | SET / CLEAR |

SET 为 `old OR src`，CLEAR 为 `old AND NOT src`。判断写意图看指令编码，不看寄存器内容。例如 `csrrs x1, mhartid, x0` 是合法读取；换成 `x2` 即使其值为零，仍是对只读地址的写尝试，必须报非法指令。

#### 5.4.2 Commit 读改写与计数器

第一版采用单个处理周期的组合读改写，退休沿写入，不额外增加 CSR 专用 FSM 状态。按 D01，接收沿与退休沿仍分开。D01/D02 已保证后续指令在写回后使用新值，不增加 CSR 前递、依赖比较、专用停顿或普通 CSR 退休后的 Flush。

1. CSR Bank 检查地址是否存在、访问权限及写意图。不存在的地址即使不读或丢弃结果也非法。写只读地址非法；对可写地址中的只读字段按 M1 规则忽略或规范化。非法访问按 D03 报异常 2，不写目的 GPR、不执行显式 CSR 写入、不退休。
2. `old` 取退休沿前的 CSR 值，不使用 EXU 阶段的快照。只有请求读取且 `rd != x0` 时才把 `old` 写回 GPR。抑制读取时不得触发读副作用。仅当指令合法、成功退休且具有写意图时，才将候选值应用掩码和规范化后执行软件写入。
3. `mcycle` 在未禁止时每拍递增，包括等待周期；`minstret` 在未禁止时仅随成功退休递增。读取计数器返回本沿自动增量前的值。显式写任一半覆盖该整个 64 位计数器本沿的自动更新，另一半保持沿前值。写 `mcountinhibit` 的当拍仍用旧的 CY/IR 位。

CSR Bank 分别处理普通软件访问、Trap 入口和 MRET 的状态更新，并提供 `mepc`、`mtvec`、中断资格及最高优先级原因。Commit 只在 `CM_IDLE` 决定是否响应中断（§5.3.2）。普通 CSR 访问无需另设可反压的请求/响应通道。

#### 5.4.3 固定 SYSTEM 指令

EXU 按 M1 §6.3 匹配完整的 32 位编码，保留操作数字段不合法或未实现的特权指令按非法指令处理。

| 指令 | EXU 交付 | Commit 行为 |
|---|---|---|
| ECALL | 同步异常，`cause=11`、`tval=0` | 进入 Trap，不退休 |
| EBREAK（含解压后的 C.EBREAK） | 同步异常，`cause=3`、`tval=0` | 进入 Trap，不退休 |
| WFI | 合法 NOP | 正常退休，PC 加 4，不暂停 IFU 或进入睡眠 |
| MRET | 返回操作，不在 EXU 读取 `mepc` 或重定向 | 正常退休，恢复状态、冲刷 EXU 并重定向 IFU |

MRET 退休沿用 `mepc` 更新 `arch_pc_q` 和取指目标，`MIE ← 旧 MPIE`、`MPIE ← 1`、`MPP ← 3`，清除 LR/SC Reservation，保留 `mcause`、`mtval` 和 `mscratch`。MRET 和 WFI 均按正常退休规则参与计数。若 MRET 恢复使能后中断仍有效，下一次 `CM_IDLE` 可立即再次进入 Trap，保存恢复地址；IFU 按 §3.3 处理连续 Redirect。

#### 5.4.4 架构事件输出（D08，已确定）

沿用 M1 §10.1 的 `event_valid` 和 [trace_t](rtl/kv32_pkg.sv#L33)，不改变字段和事件语义，不增加 `ready`。Commit 内部的 Trace Builder 使用实际退休、写回、LSU 结果及 Trap 控制信号组装事件，不独立重做一次指令执行。Trace 不得反压 CPU。

- **事件时点**：`retire`、`exception_entry`、`interrupt_entry` 互斥，分别产生 `RETIRE`、`EXCEPTION`、`INTERRUPT`。在架构事件生效的上升沿锁存 Trace，沿后信号稳定时采样 `event_valid` 和对应 Payload；无事件的沿后 `event_valid=0`。不增加执行周期。若退休后首个 `CM_IDLE` 选中中断，沿后依次观察到 `RETIRE`、无事件、`INTERRUPT`。
- **序号与开关**：独立 64 位 `order` 在每次复位后从 0 开始，每个事件记录递增前的值并递增一次，不受 `mcountinhibit` 或显式计数器写入影响。`TRACE_EN=0` 时对外 Payload 置零，保留 `event_valid` 和仿真断言；逐字段差分使用 `TRACE_EN=1`。
- **沿前与沿后**：`pc_before` 取沿前架构 PC，`pc_after` 取该沿生效的新 PC。记录原始指令、实际源操作数及实际 GPR 写回。`csr_rdata` 为沿前读值，`csr_wdata` 为规范化后的有效写值；`mstatus/mepc/mcause/mtval` 快照使用本事件更新后的状态，不得误采旧值。
- **无效与异常字段**：未使用字段置零。中断和取指失败不携带有效指令；非法编码保留按 §2.1 取得的原始编码。Trap 不伪造 GPR 写回或显式 CSR 操作。访存效果按 §4.3.1 报告，区分解码出的访存操作和实际成功的字节通道。`mem_rdata`、`mem_wdata` 保持原字节通道位置，所有未选通字节必须为零；GPR 写回的符号或零扩展独立验证。与固定 M1 比较时，仅规范化 M1 的非选通数据；M2 原始 Trace 必须先检查。被冲刷的指令、推测取指、普通 Redirect、AMO 中间读、等待和中断选择本身均不产生事件。

## 6. 带宽与时序约束

在 M1 外部协议、每请求只使用一个半字、无额外等待且没有数据访问竞争的假设下，最快每两拍完成一个半字：`Req₀ → Rsp₀ → Req₁ → Rsp₁`。若动态指令中 32 位指令占比为 `p`，仅取指带宽给出的长期 IPC 上限为 `1 / (2 × (1 + p))`。

| 指令组成 | 理想平均取指周期/条 | 取指带宽对应的 IPC 上限 |
|---|---:|---:|
| 全 16 位 | 2 | 0.50 |
| 16 位与 32 位各半 | 3 | 约 0.33 |
| 全 32 位 | 4 | 0.25 |

这是协议条件下的上界，不是实测值。D05 的请求寄存器使首笔内部请求最早在下一拍对外发送；若每次响应握手时都有可接收的新请求，稳态下仍可每两拍完成一笔事务。若 Master 每次都要等响应后的下一拍才提交新请求，理想间隔则为三拍。数据访问、重定向和反压也会降低吞吐量。单纯加深 FIFO 可以吸收短期波动，不能提高外部稳态带宽。

**待定（D09，后续优化）**：初版已选定 16 位半字取指和深度为 2 的指令 FIFO。32 位对齐取指、半字复用、Fetch Word Buffer、更深的 FIFO、外部协议的连续发请求能力或独立指令/数据端口仍为后续选项。改变取指粒度时需重新审查 PMA、跨字拼接和故障地址语义。

按 §5.2 的最短时序，Commit 每两拍最多退休一条普通 ALU 指令，**峰值为 0.5 IPC**。这与现有半字取指的最高供给率匹配，不是整机实测 IPC。选择分拍是为了简化数据依赖、中断边界和验证，并避免从 Memory Response 经前递直达 EXU 的组合路径。仍需检查 GPR 读取、分支比较到 Redirect 的路径和反压组合环。

长期方向是争取 1 IPC，不是 M2 第一版的验收指标。保留 EX/CM 的 `valid/ready` 接口；将来若提高取指带宽并允许同沿退休和换入，必须同时重新评估 D02 的数据依赖处理及中断边界。

## 7. 设计决定与后续讨论顺序

| 编号 | 状态 | M2 第一版决定 | 相关章节 |
|---|---|---|---|
| D01 | 已确定 | 单槽 Commit，空闲时检查指令边界，接收与退休分拍 | §2、§5.2 |
| D02 | 已确定 | GPR 组合读、退休沿写；等待 Commit 空闲，不前递、不做显式 RAW 比较 | §5.1 |
| D03 | 已确定 | Commit 独立维护架构 PC，统一进入 Trap；空闲时中断优先，不等待旧取指排空 | §3.3、§5.2–5.3 |
| D04 | 已确定 | EXU 译码并生成读写意图；Commit 内的 CSR Bank 完成检查与读改写，MRET 在 Commit 退休并重定向 | §3.2、§5.4 |
| D05 | 已确定 | 单槽请求寄存器，内部握手前可撤回；LSU 优先，旧 Owner 接收响应时可同拍锁存下一内部请求 | §4.1–4.2 |
| D06（IFU） | 已确定 | IF/EX Payload、半字取指与 RV32C 解压、两项指令 FIFO、四状态 FSM、异常暂停与 Redirect 排空 | §2.1、§3.1、§3.3 |
| D06（EXU） | 已确定 | 单槽、组合执行、支持同拍换入、独立操作数就绪信号；EX/CM 传递操作描述，普通跳转交付时重定向 | §2.2、§3.2、§5.1 |
| D06（Commit 结构与 FSM） | 已确定 | 单槽锁存 `ex_cm_t`，四状态 IDLE / EXEC / LSU_WAIT / TRAP；中断选择时不接令，Trap 入口统一冲刷 | §1、§5.2、§5.2.4 |
| D06（Trap 入口） | 已确定 | 同步异常与中断共用独立 `CM_TRAP`，先锁存 Trap 信息，下一拍统一进入 Trap | §5.2.1、§5.3.2 |
| D06（LSU 退休） | 已确定 | 方案 A：LSU 最终成功完成与指令退休同拍，AMO 中间读响应不退休 | §5.2.2 |
| D06（Commit ↔ LSU） | 已确定 | 命令和结果均用 `valid/ready`；LSU 空闲接令，Commit 非复位时始终接收结果 | §5.2.3 |
| D06（LSU） | 已确定 | 独立操作寄存器、六状态 FSM、单独检查周期、141 bit 结果描述，不另设结果状态 | §4.3.1–4.3.2 |
| D06（复位） | 已确定 | 共同同步复位控制与架构状态，无效 Payload 无需清零；释放后自主启动 | §1.1 |
| D07（访存规则） | 已确定 | 双路 PMA，LSU 管理 Reservation、独立 AMO 运算和跨事务锁；数据严格排序，FENCE 在 Commit 退休 | §4.3.3–4.3.6 |
| D07（平台时序） | 已确定 | 本地 RAM 在成功响应握手沿写入，复位丢弃未完成的写请求，保留已完成写入 | §4.3.7 |
| D08 | 已确定 | 复用 M1 架构 Trace，分层监视流水线、总线和事件，保留 M1 回归基线并以 Sail 独立对照；分阶段验收 | §5.4.4、§8 |

以下问题仍为**待定**。优先级仅表示建议讨论顺序，不代表实现计划。

| 编号 | 优先级 | 需要作出的决定 | 相关章节 |
|---|---|---|---|
| D09 | P2 | 评估初版取指带宽、进一步优化及性能目标 | §6 |

## 8. 验证策略与验收标准（D08 已确定，尚未执行）

本节定义 M2 的验证要求，不代表已有通过记录。先做模块单元测试和接口断言，再通过监视器核对跨模块行为，最终按架构事件进行差分验证。

### 8.1 三类监视器

| 监视器 | 观察点 | 核心检查 |
|---|---|---|
| 架构事件 | §5.4.4 的寄存输出 | 每次复位后首个事件从 `RESET_PC` 开始，`order` 从 0 连续递增；相邻事件 `pc_after` 等于下一事件 `pc_before`；对照写回、CSR、Trap 和架构访存效果 |
| 总线事务 | 外部请求、响应握手及 RAM/MMIO 实际副作用 | 全局单 Outstanding，反压期间稳定；除共同复位外每笔请求恰有一次响应，无孤立响应、重复写入、错误响应副作用或 AMO 读写间插入 |
| 流水线 | 仿真断言或 Checker 观察级间握手、Owner、FIFO、Flush、Redirect 和 LSU 命令 | 检查指令顺序和所有权；区分仍有效与已冲刷的请求，核对交付、丢弃和退休，禁止错误路径发起数据请求或显式写 CSR |

流水线调试信息仅通过仿真波形或内部 Checker 获取，不扩展正式 `trace_t` 或新增顶层 Pipeline Trace 接口。复位时各监视器同步重置在途记录，保留对迟到响应的检查。

### 8.2 从 M1 迁移监视器

不能只删除 M1 的单指令假设，必须用以下检查替代：

- **取指与指令身份**：[M1 请求检查](sim/main.cpp#L541) 和 [事件匹配](sim/main.cpp#L767) 假设只有一条已取未退休的指令。M2 允许提前取指；仿真侧按接受顺序跟踪半字、拼接、级间交付和冲刷，不用 PC 作为唯一身份。同一地址可重复取指，已冲刷的取指无需产生事件。
- **错误与在途请求**：[M1 事件检查](sim/main.cpp#L731) 要求事件发生时总线空闲，且总线错误必然触发同步异常。改为允许无副作用的 IFU 请求跨越事件边界；过期取指错误必须被丢弃，有效取指异常只有到达 Commit 并被正式处理才产生事件。未完成的 LSU 操作或 AMO 序列仍禁止进入中断。
- **同沿完成**：沿前保存本拍总线握手及数据，沿后先登记事务完成，再读取该沿的寄存 Trace。替换 [M1 访存时序检查](sim/main.cpp#L753) 和 [下一拍退休假设](sim/main.cpp#L1028)。按 §5.2.2 检查 LSU 最终成功响应与退休同沿；AMO 中间读不退休，LSU 错误经 `CM_TRAP` 产生异常事件，SC 不匹配无需物理请求。
- **内外握手分离**：外部请求一经呈现不可撤回，内部按 §4.1 处理。仲裁器允许旧响应与新内部请求同拍交接，旧响应必须归沿前 Owner；不得把它误记为外部同时收发。独立核对 LSU 命令、实际事务和架构效果，不能仅凭退休结果推断无重复副作用。

### 8.3 差分验证与外部输入

- 保留可独立编译运行的 M1 基线，用于微架构回归。对相同镜像、初始状态和确定性输入，按每次复位后的事件序号逐项比较 M1/M2，不比较执行周期或推测取指次数。失败时报告首个分歧及相关事件和总线上下文。
- Sail 是独立的 ISA 参考，匹配 ISA、特权级、CSR 和平台配置。M1 与 M2 可能共享缺陷，不能用两者一致代替 Sail。Spike 可作补充。运行与目标配置相符的 RISC-V Architecture Tests，记录适用范围与跳过原因。
- 对中断、Timer 和 MMIO，按架构边界对齐输入及读值；另用按周期注入的测试验证真实时序。`mcycle` 等时间相关读数应采用受控采样或独立的逐周期计数检查，不能简单忽略差异，因为读值可能改变后续控制流。

### 8.4 分阶段验收

| 阶段 | 通过条件 |
|---|---|
| A 公共接口 | 公共类型和接口编译、Lint 检查通过，工具、参考模型及测试版本已记录 |
| B IFU / Arbiter | 拼接、反压、重定向、过期响应排空、Owner 切换和缓冲容量测试通过 |
| C EXU | 译码、运算、操作描述、跳转及同拍换入测试通过 |
| D Commit / CSR | 退休、精确异常、中断、CSR、计数器、MRET 和 Trace 采样测试通过 |
| E LSU / Atomic | 数据通道、PMA、LR/SC、AMO 排他和错误路径测试通过 |
| F Core 集成 | M1 适用回归与 M2 专项测试通过，随机请求反压、响应延迟、故障注入和复位下无协议断言失败 |
| G 架构对照 | M1 确定性回归、Sail 差分及适用架构测试通过，无未解释的事件差异 |
| H FPGA | 固件可重复运行，确认 RAM 写入边界与推断结果，提交资源及目标时钟的时序报告 |

各阶段保留测试命令、版本、随机种子、通过/失败/跳过数量、跳过理由和已知限制。仿真超时应报告为测试失败并保留现场，不能变造为 CPU 访问异常。正式的形式化证明不作为 M2 强制验收项，仿真断言仍须运行。

### 8.5 定向测试与断言清单

以下条目是尚待实施的检查，包含正常路径、竞争条件和错误路径。

- **D01 接收与退休**：检查 `!(retire && ex_cm_fire)`；非空闲时 `ex_cm_ready=0`。覆盖连续 ALU 指令、长延迟 Load、退休后立即满足中断条件且下一条为 Store 的场景。
- **D02 操作数**：Commit 忙时 EXU 可持有指令但 `ex_cm_valid=0`；分别验证较老指令成功写回后使用新值、较老指令异常时丢弃年轻指令。
- **D03 恢复地址**：检查提前 Redirect 不改变架构 PC；跳转退休后中断保存目标地址；第二半字取指故障保存指令起始 PC 和故障半字地址。覆盖已接收的 Load 报错与待处理中断竞争，以及空闲时中断优先于 EXU 异常 Payload。
- **D03 中断入口**：将 M1 的全局空闲断言改为检查无未完成数据访问且不在 AMO 序列中。延迟旧取指响应，验证在其返回前可进入中断、旧响应报错不触发新异常、处理程序取指遵守单 Outstanding；另测旧响应与入口同拍。
- **D04 CSR 访问**：覆盖六种编码、读写抑制、非零寄存器持零值、只读地址与只读字段、缺失地址、`rd=rs1`、连续写读同一 CSR 和紧随其后的 GPR 消费者。检查非法访问不产生显式写回。
- **D04 计数器与 SYSTEM**：检查计数器沿前读、显式写入计数器高或低 32 位与自动进位竞争、`mcountinhibit` 生效边界；验证 ECALL/EBREAK 不退休、WFI 正常退休、写 `mepc` 后立即 MRET，以及 MRET 退休后再次中断的恢复地址和事件顺序。
- **交付与冲刷**：随机反压下不丢、不重、不乱序；旧输出与 Redirect 同拍、年轻跳转与更老异常同拍、跳转被长期反压。
- **D06 取指与拼接**：覆盖连续压缩指令、混合长度、跨字拼接、同拍收发时选择旧地址对应的半字、非法压缩编码和长指令前缀。验证两项 FIFO 同拍进出与容量预留，EXU 持续反压时不溢出。
- **D06 异常与冲刷**：在首半字或第二半字 PMA 拒绝、响应报错时，检查仅生成一条异常，`IF_FAULT` 停取但仍可出队。在拼接、请求反压、等待响应、响应握手和异常暂停时重定向；覆盖 `IF_DRAIN` 期间旧响应报错与连续目标 A → B → C。
- **D05 同拍收发**：覆盖 IFU 连续请求、IFU 与 LSU 双向切换、双方同时申请时 LSU 优先、无新请求时释放槽位。检查旧响应只交给原 Owner，新请求最早下一拍对外呈现，外部 `req_fire` 与 `rsp_fire` 不同拍。
- **D05 反压与冲刷**：外部长期不 Ready 时请求和 Owner 保持；IFU 输出满且 LSU 等待时响应仍可排空；Redirect 与错误响应同拍时不续发旧路径请求；AMO 读响应完成沿不得换入 IFU 请求。检查无重复响应或重复 MMIO 副作用。
- **D06 Commit FSM**：检查退休、同步异常入口、中断入口互斥；`ex_cm_fire` 时输入起始 PC 等于沿前 `arch_pc_q`；`lsu_result_valid` 仅出现在 `CM_LSU_WAIT`。覆盖中断选择当拍阻止交付、下一拍在 `CM_TRAP` 统一冲刷和重定向。
- **D06 LSU 握手**：检查非复位时 `result_ready` 常高；按 `cmd_fire` 和 `result_fire` 核对在途操作数为 0 或 1。覆盖长时间等待、错误返回和复位，检查不重复启动、无孤立结果、无重复完成。
- **D06 LSU 退休**：检查最终成功响应与退休同沿且只退休一次，禁止同沿接收下一条 EXU 指令。覆盖 AMO 读阶段不退休、任一阶段出错只进入 Trap，以及 SC 不匹配时无总线请求仍正常退休。
- **D06 EXU**：验证空槽接收、满槽保持、同拍交付与换入、正常反压期间 Payload 稳定。跳转受阻时不重定向，交付时只重定向一次且不换入；Commit Flush 当拍禁止两端握手。检查压缩跳转链接地址、JALR 低位清零、IFU 异常透传及 `rd=x0` 仍执行必要访问。
- **依赖与精确状态**：覆盖 §5 的数据依赖、Load 成功与失败、CSR/MRET、空流水线中断、跳转后中断、错误路径异常与 Store 被冲刷。
- **D07 数据与权限**：覆盖所有合法字节通道、符号扩展和读写掩码；并发查询取指与数据 PMA；验证非对齐优先、PMA 拒绝不发请求，以及无 Reservation 的 SC 仍须检查权限。FENCE 不产生数据事务、不清空取指 FIFO。
- **D07 原子与复位**：SC 匹配后施加请求反压，验证只判断和消耗一次；覆盖重叠和非重叠写。检查 AMO 读响应沿不能换入 IFU，读失败不写、写失败不写回、退出后释放锁。复位后 Reservation 和原子锁均无效。
- **D06 复位隔离**：随机初始化无效 Payload，覆盖各级受阻、部分取指、待处理 Trap 及 AMO 两阶段间复位。检查复位期间无握手、无事件，释放后首个取指地址为 `RESET_PC`，不出现旧响应或旧指令副作用。
- **D07 RAM 写入边界**：覆盖字节、半字和整字写。请求接受后施加响应反压，验证成功握手前数组不变；在响应前或原定响应沿复位应读回旧值，成功响应后复位应保留新值且未选通字节不变。补测写入只发生一次，并重新检查 FPGA RAM 推断与时序。
- **架构对照**：按事件而非周期对照架构行为，单独监视总线握手和副作用。对中断边界、时间和计数器使用匹配的采样条件。按接口分别应用稳定性断言，避免把外部不可撤回规则误套到内部可撤回请求。
