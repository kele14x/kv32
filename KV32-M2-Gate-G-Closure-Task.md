# KV32 M2｜Gate G 架构验证收尾任务书

**直接交给开发 Agent 的指令**

> 在当前 KV32 仓库执行本任务书。先从全新构建目录复现基线，再修复判定器、对齐参考模型、逐项裁决差异并重跑 Gate G。提交给用户的是实际代码变更、永久回归、可复现命令和逐项证据，而不是计划。无法证明正确就保留失败。不要自行 Git 提交、推送、烧录或开始 D09。

## 1. 起点与交付范围

当前默认实现是 M2，不是待迁移的 M1。先读 [M2 设计规格](KV32-M2-Design-Spec.md) §1、§4.3、§5.3–5.4、§8，再读 [M1 继承合同](KV32-M1-Design-Spec.md) §3、§5–10、[工具说明](TOOLS.md)、[架构测试说明](arch-test/README.md) 和当前 `Makefile`。`docs/history/` 是历史委托，不是待执行清单。无需聊天记录、旧独立审查报告或任何旧 `build/` 文件。

| 对象 | 用途 |
|---|---|
| M1 `6634fdbc1f3da8d1bea8595feb1ade5247608c80` | 固定、独立构建的回归参考；不可用当前 M2 编译结果代替 |
| M2 `87887b3a9304fc8eaaa956925c6b8291ca7f321c` | 已实现流水线及第一轮整改的源码锚点；不是 Gate G 签核标签 |
| 接手时的实际 HEAD 与工作树 | 唯一开发起点。文档提交会改变 HEAD，须重建，禁止改签旧结果或回退用户工作 |
| Sail 0.16、ACT4、riscv-tests | 使用仓库锁定的工具和依赖版本；记录实际 revision、工具版本、执行环境和配置 |

**目标**：证明默认 KV32 M2 的确定性架构行为符合合同，证明判定器能拒绝错误，并使所有适用测试从干净检出可重建。M1/M2、Sail、ACT4、上游 ISA 四条证据链缺一不可。Gate H 的 Quartus、引脚、电气、时序和上板不在本轮，不得由 Gate G 代签。保留三级流水线、无前递、Commit 分拍、单 Outstanding、M-only、RAM 成功响应沿写入等 D01–D08 决定。

### 开发纪律

- 先检查 `git status --short --branch`、`git rev-parse HEAD`、`git submodule status --recursive`、`git cat-file -e '6634fdbc1f3da8d1bea8595feb1ade5247608c80^{commit}'`。记录起点和未提交改动。若缺 M1 历史或工具，说明具体缺口，继续无依赖工作。
- 输出只放本轮新建的 `build/gate-g-*/`，保存修前与修后两个独立运行目录。禁止清空旧目录、修改第三方预期、回写旧报告、擅自安装或升级工具、切换用户分支或重置仓库。子模块未初始化时，在有授权的干净检出中按现有 pin 初始化；不移动有本地工作的子模块。
- 可以修改比较器、配置适配、测试、构建入口和必要文档。**只有独立证据证明 DUT 违反合同才改 RTL**，修之前先写最小失败用例。不得为了贴合 Sail 改 `mcause`、引入 U 模式、放宽 PMA 或改变 Reservation。ISA 和项目合同确有矛盾时给出证据，单列待裁决，不私改合同。
- 不删断言、不按用例名放行、不把 FAIL 改名为 SKIP/PARTIAL。先比较可确定字段再分类。工具错误、超时、解析失败、错误身份、空轨迹或无证据的截断都不是正常的架构差异。单项阻塞不能取消其他测试。

## 2. 历史基线：用于定位，不是新一轮结果

下表来自整改后、实现提交前的产物。之前复审确认主要输入文件与 `87887b3` 相符，但构建记录的 HEAD 更早。全新运行须按名称、输入和首差对账，**不得把历史数字设为通过门槛**。

| 运行 | 历史观察 |
|---|---|
| 内部回归 | 常规和 Docker 各 2,155 PASS；Native 额外 seed 7 和双 Trace 各 2,160 PASS。不是四套互不重叠的样本。 |
| 固定 M1/M2 广域 | 1,323 PASS、731 SKIP。旧广域清单不在 Git 中，本轮必须补生成入口。 |
| Sail | 2,160 条输入，83 未入选。2,077 条入账：1,249 PASS、205 PARTIAL、585 SKIP、0 XFAIL、38 FAIL。205 项中 84 到共同终点，121 在控制流处提前停止。 |
| ACT4 | 新生成 124 个 ELF，123 PASS、1 FAIL：`Sm_mcause-00.elf`。旧 ELF 的 XFAIL 不能覆盖本次失败。 |
| riscv-tests | 零等待、反压各 65 PASS、5 个已声明的不适用项。 |

### 38 项 Sail 首差定位表

`{zero,stalled}` 表示两个独立用例；不要将压力重跑当成不同根因。每一行都要给出可复跑最小样例、首个分歧的两侧输入与事件、独立预期和最终结论。

| 类别 | 数量 | 旧用例名或展开式 | 首要排查点 |
|---|---:|---|---|
| `kind`：Sail 退休、DUT 异常 | 6 | `load_uart_omitted`、`store_uart_omitted`、`platform_uart_bad_busy_{sh,lw,sw,sb}` | 地址是否映射、访问方向和宽度、UART 忙时非法访问是否仍应报错 |
| `kind`：Sail 中断、DUT 退休 | 10 | `csr_masks_0_{zero,stalled}`、`calibration_csr_counter_reset_pending_{0_0,13_29}`、`platform_irq_timer_{zero,stalled}`、`platform_irq_timer_future_{zero,stalled}`、`platform_platform_demo_{zero,stalled}` | Timer 初值、CSR 使能生效沿、IRQ 采样边界、参考启动代码消耗的时间 |
| `mem.write.presence` | 14 | `atomic_{overlap_byte,overlap_half,overlap_byte_lane1,overlap_byte_lane2,trap_loss,illegal_loss,handler_lr}_{zero,stalled}` | SC 是否匹配，重叠写、Trap、处理程序中的 LR 和 MRET 如何影响保留状态 |
| `csr.wdata` | 6 | `csr_masks_{4,5,6}_{zero,stalled}` | 软件写 `mcause` 的完整输入、Interrupt 位、WLRL 合法集合和读回 |
| `mret.transition` | 2 | `atomic_mret_loss_{zero,stalled}` | M2 的 M→M 与 Sail 的 M→U；先判断模型是否真正支持目标 M-only 配置 |

对 121 条提前停止的 PARTIAL，重建逐例列表，按**第一个不可比来源**分组。对其余 84 条同样记录未比较字段和覆盖范围。历史汇总无法重建的用例不得默默省略，须说明替换测试或生成条件。另对 585 条 SKIP 和 83 条未入选按原因分账，区分负控、校准、复位、注入错误、外部 IRQ 与真实缺失的架构覆盖。

## 3. 第一阶段：先证明判定器能判错

优先检查 `tests/run_sail_diff.py:171–501、511–566、569–642、665–695、764–781`、`tests/test_sail_diff.py`。先用现有函数复现，再提交为永久、可单独运行的测试；另测 CLI 分类、报告与退出码。每个负控都要有只改一个目标因素的正控。若被无关的文件校验提前拒绝，不算命中了比较器检查。

### G1. 独立验证每侧控制流和访存

- 现有比较器仅在 `sail_next != event_pc_after` 时利用依赖信息检查分支。改为从各自已知的沿前寄存器、PC、原始编码及实际长度独立重算合法退休指令的分支方向、JAL/JALR 目标和链接地址，以及 Load/Store/原子有效地址。不以 Trace 自报的源值、目标地址或 DUT 解码作为唯一预期。无论双方下一 PC 是否一致，先校验每一侧内部关系。只有两侧各自正确且差异能追溯到受控输入时，才允许判为不可对齐。
- 必测：在 `0x80000200` 读 `mstatus` 到 x7，DUT 为 `0x1800`、Sail 为 0。`0x80000204: bne x7,x0,+8` 的 DUT 正确下一 PC 是 `0x8000020C`，Sail 顺序为 `0x80000208`。让 DUT **错误地也走 `0x80000208`**，即使之后两侧都写对 `tohost` 也必须在该分支 FAIL，不能只是无 mismatch 的 PARTIAL。补测带不同基址却“恰好相同”的 LBU 地址、JALR、压缩分支。
- 保留已修过的确定性 LBU 错地址、读值与 GPR 同时改错、非零 lane、空/截断及混杂豁免负控。新增正常退休却带非零 Trap 字段、Store 的源操作数与数据不符、伪造 epoch 起点、错误计数器、无关寄存器 dirty 等检查。无效字段规则按规范执行，不可把数据差异自动转成非确定性。

### G2. 修复 Sail 启动代码污染可见内存

- 当前 `prepend_mtvec_stub` 会替换复位 JAL 并向 RAM 尾部注入代码。优先通过经本机验证的 Sail 配置或模型初始化设置 `mtvec`，避免修改 guest 可见内容，不猜测 Sail 选项。若确需启动桩，在比较起点前恢复原内存和受影响状态，验证一致；做不到时必须识别受影响的读取、取指、原子访问及实际重叠区，明确报告输入不等价并提供独立等价回放，不能豁免整段地址。
- 永久夹具：从 `0x80000000` 跳至 `0x80000200`，再以 `LW` 读取复位字。历史示例原字 `0x2000006F`，被替换后为 `0x7E11F06F`。正确读取原字必须通过；故意返回补丁值必须失败。用可变目标和不同布局再测一次，值由原 ELF 推导，不写死在比较器。检查启动桩末端区域和部分覆盖。历史适用 Trace 未见该数据读取，故它是新负控，不是 38 项的既定根因。
- 校验启动前后 ELF 入口、`PT_LOAD` 含 BSS、权限、初始 GPR/CSR、计数器和 IRQ 输入；将真实模型限制写入报告。不得忽略参考模型进入非 M 态的事件或将解析耗尽视为正常结束。

### G3. 收紧比较边界、来源与测试身份

- `tests/run_m1_m2_diff.py:203–211、296–334`：UART 状态采样可不同，但各侧 LW 写回必须等于各自读取值，保留位仍须合法；输入相同且对齐时不要仅因“可能依赖时间”停止全部后续比较。对冻结后的 `mcycle/minstret` 用显式写入、抑制位和采样边界建立独立预期。加入现有 `counter_frozen_fixture`、UART 返回 0 却写回 1、非法 STATUS=2、首个不可比事件的确定字段被改等负控。
- `tests/kv32_provenance.py:89–132、243–291`：区分硬件构建身份、测试生成器身份、执行身份与比较器身份。绑定实际输入、编译参数、模型、ELF、配置和执行参数。若只改比较器，可在确认硬件和原始输入完全匹配后生成一份有独立身份的**新分析结果**；不得把过时的 runner 结论当成本轮 PASS。旧 HEAD 或路径不匹配时重建，不手改 sidecar。固定 M1 必须来自指定 Git 对象，不能仅凭“没有 M2 清单”断言是 M1。
- `tests/run_riscv_tests.py:132–189` 和 `tests/run_arch_tests.py:95–129`：测试身份绑定来源、名称和可执行镜像；重复 ELF 冒充不同用例须拒绝或提供明确的合法别名依据。校验进程退出、有效周期、退休数、严格类型的 `tohost`、串口字节/帧数、版本与参数，拒绝重复 JSON 键、布尔值冒充整数、成功摘要配失败退出。非法 CLI 负例必须命中预期原因，不能仅看退出非零。

## 4. 第二阶段：按契约裁决 38 + 1 及提前终止项

给每个异常案例分配一个主要根因：`RTL_BUG`、`CHECKER_BUG`、`MODEL_CONFIG`、`PLATFORM_INPUT`、`PERMITTED_DIFFERENCE`、`UNRESOLVED`。分类不是自动豁免。必须提供 M1/M2 章节、适用 ISA 条款或模型源码/配置证据及可重复的正负控。先修判定器和配置，再判断是否需要修改 DUT。

1. **MMIO / IRQ**：建立 KV32 地址、方向、宽度、外部接收沿前快照及异常原因的独立表。按确定的架构边界提供相同 IRQ/Timer 输入，区分 `CM_IDLE` 选择和 `CM_TRAP` 入口，验证已接收故障优先、中断恢复地址、MRET 后立即再入。不能同步的真实周期压力测试另用独立逐周期模型核对，保留原始时序差分状态。
2. **LR/SC**：按动态事件重建一个字粒度 Reservation 状态，覆盖重叠 SB/SH、同值写、不重叠写、Trap、MRET、处理程序内重建、失败 SC 消耗。独立核对 SC 返回值和是否真实发出 Store。证明项目策略是否在适用 ISA 允许范围内；不能全局忽略 `mem.write.presence`，也不能简单强制两颗实现的所有 SC 必须同结果。
3. **M-only / CSR**：核实当前 Sail 0.16 的实际模式和可用配置，固定 `MPP`、`mepc`、MRET、IRQ、`mcause` 语义。核对 `KV32-M1-Design-Spec.md:421–426` 和 `rtl/kv32_csr.sv:108–113`：同步不支持码规范化为 0，中断不支持码保留 Interrupt 位并规范化为 3。分别验证写入 8、完整非法高位编码及合法控制组。不能把参考模型行为写成“Sail 总保留一切软件写入值”。
4. **ACT4**：全新生成并运行 `Sm_mcause-00.elf`。历史 case 9 / `b_8`，指令 `0x34231073`，x6 为 0 而预期 8，`tohost=3`。上次三个 `PT_LOAD` 一致但原始 ELF 哈希不同。保留原始 SHA-256 和现有精确绑定，优先修正可复现构建和配置。可增加只读诊断指纹：入口、架构与 ELF flags、段顺序、加载地址、大小/权限、实际加载字节及零填充、测试源码和配置。**相同加载段不能自动继承 XFAIL**。若需要变更豁免身份规则，给出逐字段理由、同名不同加载内容及混合错误负控，独立批准前保持未通过。
5. **共同终点**：对 121 条提前停止项明确最后一致位置和首个不可比字段，优先通过受控输入重放至同一合法终止事件。对所有 PARTIAL，仍须核验可比较字段及其余路径。不得用原始轨迹等长代替终止检查；不得将启动前缀、合法尾部之外的记录任意丢弃或跨首差搜索重同步。

**差异策略**：先保留原始判定，再单列经审查的差异。新增或扩大例外必须交独立复审；未获批准前只产出候选说明，绝不自行改绿。例外须绑定具体模型、测试身份、事件、字段、期望与实值、适用边界和终止证据。任何额外不相关差异、过期签名、意外 PASS、工具故障或未比完的后缀都不能靠已知例外放行。

## 5. 第三阶段：让全新检出可以复跑

**必须补齐缺失的 M1/M2 广域清单生成器和统一验收入口。** 目前 `make review-fix-test` 的 UART 夹具不代表广域集，历史 `build/` 清单也不受 Git 管理。以下约定为本轮新增入口，不是预装目标：

- `make gate-g-unit BUILD_DIR=...`：不依赖旧产物，重建 G1–G3 及差异分类负控，明确报告正例、拒错理由、跳过及缺依赖。复用已有 `make review-fix-unit`。
- `make gate-g BUILD_DIR=...`：在新目录按依赖顺序执行主回归、广域 M1/M2、完整 Sail、两轮上游 ISA、全量 ACT4，生成统一账本。可复用现有 Make 目标和脚本；每条路径在自身执行环境中完成身份校验。单轨失败时继续独立轨道，汇总最终退出非零。禁止回退最新旧结果。只运行过滤子集时不得标全量。
- 从已经校验的本轮 Native 结果、确定性夹具定义及 ELF 构建广域清单。兼容 `tests/run_m1_m2_diff.py:105–134` 的 `cases` 项：`name`、`elf`、`args`、`expect_tohost`、必要时 `skip_reason`；哈希和选取理由放配套来源清单或同步升级读写两端。`expect_tohost` 取自独立夹具约定，不取 DUT 实际输出。记录坏 ELF、CLI、校准、预期 guest 失败、IRQ、复位、故障等包含和排除规则。旧 1,323/731 只用来解释覆盖变化。

### 5.1 当前可用的分项入口

下面是原生模板，不是已执行的结果。使用 Bash，从仓库根目录执行。`RUN` 每轮重新创建，失败的目录也保留；修复后从新目录重建。交叉工具链、Sail 和 ACT 环境须就绪。`make deps-init` 只初始化固定 Git 依赖，不安装原生 Sail。按 [TOOLS.md](TOOLS.md) 使用已授权环境；若用容器，勿把容器内路径当成宿主源码路径。

```bash
ROOT=$(git rev-parse --show-toplevel)
cd "$ROOT"
mkdir -p "$ROOT/build"
RUN=$(mktemp -d "$ROOT/build/gate-g-XXXXXXXX")
N="$RUN/native"
U="$RUN/upstream"
M1=6634fdbc1f3da8d1bea8595feb1ade5247608c80
SAIL_DIR=${SAIL_DIR:-"$ROOT/deps/sail-0.16"}
make review-fix-unit BUILD_DIR="$RUN/unit"
make lint test BUILD_DIR="$N" FIRMWARE_OUT="$RUN/firmware"
```

主回归成功后，手动或由新编排器绑定本轮输出的**确切** `results.json`。若要重建历史 seed 7 的覆盖，先在此构建上额外执行 `python3 -B tests/run_tests.py --pipeline-version 2 --sim "$N/obj/kv32_sim" --build-dir "$N" --firmware-elf "$RUN/firmware/kv32-firmware.elf" --random-seed 7`，记录选用哪次结果。不要在回放期间并发重建同一二进制。

```bash
make sail-diff BUILD_DIR="$N" RESULTS_JSON="${RESULTS_JSON:?set exact path from this run}" SAIL_DIR="$SAIL_DIR"
```

下列 M1 对照使用本轮生成的广域 `DIFF_MANIFEST`，不是手填的旧 `build/` 路径；`--out-dir` 指向尚不存在的目录。

```bash
mkdir "$RUN/m1-src"
git archive --output="$RUN/m1.tar" "$M1"
tar -xf "$RUN/m1.tar" -C "$RUN/m1-src"
make -C "$RUN/m1-src" build BUILD_DIR="$RUN/m1-src/build/fixed"
python3 -B tests/run_m1_m2_diff.py --m1 "$RUN/m1-src/build/fixed/obj/kv32_sim" \
  --m2 "$N/obj/kv32_sim" --manifest "${DIFF_MANIFEST:?generate from current fixtures}" --out-dir "$RUN/m1-m2"
```

上游测试第二轮使用本轮同一模拟器和 ELF 清单。ACT4 另用专用配置及全新源码归档，不套普通 128 KiB RAM 配置，不设 `EXTENSIONS` 过滤。

```bash
make riscv-tests BUILD_DIR="$U" RISCV_TESTS_ARGS='--seed 1 --req-stall 0 --rsp-stall 0'
python3 -B tests/run_riscv_tests.py run --pipeline-version 2 \
  --manifest "$U/riscv-tests/manifest.json" --sim "$U/obj/kv32_sim" --build-dir "$U" \
  --seed 7 --req-stall 3 --rsp-stall 5
make arch-test BUILD_DIR="$RUN/act-build" SAIL_DIR="$SAIL_DIR" ACT_JOBS=4
```

### 5.2 其他已知偏差

固件启动 ABI 与 Gate G 判定器分开处理。`firmware/start.S:8` 载入 `__stack_top`，`firmware/link.ld:43–47` 在 BSS 后留 8 KiB；继承的 M1 §3.3 要求初始 SP 等于 16 字节对齐的 RAM 上限。单独修复链接布局并校验静态数据不侵入栈、默认 SP 为 `0x80020000`，分别重建 bench 和板固件并检查反汇编；若 ABI 意图确需变更，交用户确认。记录哪些 ELF 因此变化，不与判定器修改混为同一根因。其余板级工具、引脚和物理问题另列 Gate H。

## 6. 如何判定收尾成功

本轮交付可审阅代码与自动测试。在新建的 `$RUN/evidence/` 中输出 `KV32-M2-Gate-G-Report.md`、`gate-g-summary.json`、`case-disposition.json`、`source-manifest.sha256` 及复现所需的实际日志索引。关键判定、永久夹具和生成器必须随源码交付，不能只放在被忽略的目录里。

1. **可复现**：记录实际 HEAD、提交外修改及新增源码指纹、判定器/配置/模型/编译参数、模拟器和 ELF 哈希、来源清单、命令、退出码、输入刺激及种子。基于最终修复树的新空目录完整重跑一次。若后来提交改变 HEAD，重新构建再签核。
2. **可对账**：逐项覆盖旧 38 FAIL、1 个 ACT 失败、121 个未到终点的 PARTIAL、其余 PARTIAL 和新出现的差异。每项给出原名、动态事件/PC、首差字段、双方值、原因、规范依据、改动、正负控、终止证据及状态。按完整 PASS、PARTIAL、SKIP、XFAIL、FAIL、BLOCKED 互斥计数，未入选单列；分母、比较事件数、退休数、覆盖增减均能回查。区分“未复现”与“已修复”。
3. **失败判据**：任何未解释的确定性错误、判错负控漏报、未裁决的控制流提前终止、未授权的豁免或覆盖缩减、未完成的必需轨道均不得签核。`FAIL` 与依赖缺失的 `BLOCKED` 分开。只修复报告分类，不算修复被测问题。PARTIAL 绝不计为完整 PASS，不能仅凭脚本退出 0 判定 Gate G 通过。
4. **可交复审**：四条轨道都已执行，所有必需比较达到共同终点或有独立批准的等价验证，已知差异严格限定且没有新增未解释失败；报告可称“Gate G 候选，待独立复审”。无法满足时先列阻塞项、最短复现、所需决策，照常交付已完成的工作。不要代签 Gate H。

最终用中文回答：**Gate G 当前判定 → 还剩哪些非 FPGA 问题 → 各轨道结果及证据 → 建议独立复审的命令**。不要提交 Git、推送、换分支、重写历史、烧录或执行 D09 优化。
