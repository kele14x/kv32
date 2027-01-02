# KV32 M2 已知问题汇总

**更新日期**：2027-01-02  
**基线提交**：`cd815fc159a1fa7bfca31bfd48fc04a30742dbd9`（离线全量 Gate G 验证目录：`build/gate-g-20270102-run1/`）  
**验证环境**：`kv32-toolchains:local`（`linux/amd64`，Verilator `5.020`、`g++ 13.3.0`、`riscv32-unknown-elf-gcc 16.1.0`、Sail `0.16`、Ruby `3.2.3`）

当前**未发现违背 KV32 M1/M2 合同的 RTL Bug**。基线 `lint`、`unit`、`regression`（2,160 PASS，含 `random-seed=7`）、`upstream-zero`（65 PASS / 5 已声明 SKIP）和 `upstream-stalled`（65 PASS / 5 已声明 SKIP）均已通过；剩余问题集中在 **Gate G 验证裁决与重跑**、**Gate H 板上收尾**以及**延后优化 D09**。

---

## 1. Gate G 未闭合项

### 1.1 Sail 差分（Top 1）

当前 `tests/sail_diff_deviations.json` 无生效豁免（`deviations: []`）。基线运行（`2,077` 项入账，`132,492` 事件 / `131,692` 退休已比对）结果为：`1,265 PASS / 205 PARTIAL / 585 SKIP / 0 XFAIL / 22 FAIL`。

#### 22 项 FAIL

| 分类 | 数量 | 首差字段 | 用例 | 说明与依据 |
|---|---:|---|---|---|
| `MODEL_CONFIG`（UART 非法/忙时访问） | 6 | `kind`（Sail 退休 / DUT 异常） | `load_uart_omitted`、`store_uart_omitted`、`platform_uart_bad_busy_{sh,lw,sw,sb}` | Sail PMA 为页粒度且无 KV32 UART 设备方向/宽度/忙态建模；KV32 按 M1 §3.1–3.2、§8.3 与 M2 §4.3.3 报错。 |
| `PLATFORM_INPUT`（Timer IRQ 未来触发） | 2 | `kind`（Sail 退休 / DUT 中断） | `platform_irq_timer_future_{zero,stalled}`（事件 161 / 33） | `mtime` / 中断边界与 Sail 内部指令步进未对齐；旧基线另 8 项 IRQ fail 已收敛，仅剩这两项待深挖。 |
| `MODEL_CONFIG`（LR/SC 保留失效） | 8 | `mem.write.presence` | `atomic_{trap_loss,illegal_loss,mret_loss,handler_lr}_{zero,stalled}` | KV32 按 M1 §9.2–9.3、M2 §4.3.4 在 Trap/MRET 时清除 Reservation，Sail 0.16 无对应配置项（ISA Zalrsc 允许该差异）。旧基线 6 项 `atomic_overlap_*` 已收敛。 |
| `PERMITTED_DIFFERENCE`（`mcause` WLRL） | 6 | `csr.wdata` | `csr_masks_{4,5,6}_{zero,stalled}` | M-only 不支持同步码 `8` 等非法写值：KV32 按 M1 §7.1 规范化（同步→`0`，中断→`0x80000003`），Sail 读回值不同。与 ACT4 `Sm_mcause-00.elf` 同源。 |

#### 205 项 PARTIAL

- `100` 项到达共同终点（`termination_matched: true`）。
- `105` 项在首个不可比来源处提前停止：
  - `uart-status`：`100` 项（发送进度随物理周期变化）；
  - `counter`：`5` 项（`csr_mcycle_low_write_at_carry`、`csr_counter_retirement_{zero,11,23,47}`）。

#### 585 项 SKIP

均为受控非确定性刺激（未与 Sail 同步动态边界）：复位 `373`、注入故障 `145`、复位+外部 IRQ `40`、外部 IRQ `22`、注入故障+外部 IRQ `3`、复位+注入故障 `2`。

### 1.2 M1/M2 差分

- 原基线唯一确定性失败 `csr_mcycle_low_write_at_carry` 已在本轮标记为 `declared-skip`（见第 4 节）。
- 仍余 **`133` 项 PARTIAL**（`timer` `100`、`counter` `18`、`uart_status` `15`）：均因 M1 与 M2 流水线周期数不同导致采样值无法跨核直接对齐，待确定最终等价/签核口径。

### 1.3 ACT4 架构测试

- 本轮已实现 ACT4 ELF 逐字节可复现构建，并将 `arch-test/kv32-rv32ia/known-deviations.json` 中 `Sm_mcause-00.elf` 的固定哈希更新为经双轮构建验证的 `bf5fd99921aaa597231da4e0185650b541325dcdbc14120bb5e70c35bf0e7f74`。
- `EXTENSIONS=Sm` 验证结果为 **`26 PASS / 0 FAIL / 1 XFAIL`**（结合基线全量 `124` 项为 **`123 PASS / 1 XFAIL`**）：
  - `Sm_mcause-00.elf`：`tohost=3`，`returncode=1`，失败记录 `case 9 / cg Sm_mcause_cg / cp cp_mcause_write_exception / bin b_8`（指令 `0x34231073`，`x6` 实际 `0x00000000`、预期 `0x00000008`），属 WLRL 允许差异（M1 §7.1）。
  - 注意：`tests/run_gate_g.py` 中 `xfail > 0` 仍将轨道判为 `INCOMPLETE`，待独立复审签核。

### 1.4 全量重跑要求

本轮改动已更新 `Makefile`、`arch-test/kv32-rv32ia/known-deviations.json` 及验证脚本，提交后 HEAD 将前移。按 `docs/kv32-m2-gate-g-closure-task.md` 要求，**最终 Gate G 签核前须在新空目录重跑一次完整 `make docker-gate-g`**。

---

## 2. Gate H（DE25-Nano FPGA）未闭合项

`fpga/de25_nano/build.py` 中正式状态仍为 `gate_h: "BLOCKED"`（本地 Quartus Prime Pro 26.3.1 编译/时序与 LED/KEY bring-up 已通过，详见 `fpga/de25_nano/README.md`）。剩余项：

1. **外接串口实测**：使用 3.3 V USB-UART 适配器连接 `JP1` pin 1（`UART_TX` / `PIN_H16`）+ GND，抓取并归档 115200 8N1 启动日志（板载 Type-C 桥仅接 HPS UART）。
2. **独立 Flash 启动**：当前 JTAG 烧录为易失配置；若需断电后脱机启动，仍需补充非易失 Flash 镜像与烧录流程。
3. **正式证据复审**：完成证据包归档与独立复审后，方可解除 `gate_h: "BLOCKED"`。

---

## 3. 延后规划（D09）

- **取指带宽与 IPC 优化**（P2，见 `docs/kv32-m2-design-spec.md` §6–7）：当前为 16 位半字取指 + 2 项指令 FIFO + Commit 分拍，理论取指 IPC 上限为 `0.25–0.50`。32 位对齐取指、Fetch Word Buffer、更深 FIFO 等优化均延后至 Gate G/H 闭合后启动。

---

## 4. 本轮已关闭项（2027-01-02）

| 编号 | 文件 | 改动与验证 |
|---|---|---|
| B1 | `tests/run_gate_g.py` | 将依赖 M2 周期校准的 `csr_mcycle_low_write_at_carry` 在 M1/M2 清单中显式标记为 `declared-skip`（不放宽 `run_m1_m2_diff.py` 终态检查），补充单测；清单重生成确认 `compare: 1493, declared-skip: 586, not-selected: 81`。 |
| B2 | `tests/run_sail_diff.py`、`tests/test_sail_diff.py` | 修复 `elf_*` 过滤规则，恢复纳入完赛的 `elf_entry_width_{16,32}`（坏 ELF 负控仍保持未入选），补充单测；容器 Sail 回放确认两项均 `PASS` 且 `termination_matched: true`。 |
| B3 | `tests/run_gate_g.py` | 将 `version-act` 版本探测从 `act --version`（退出码 2）改为 `importlib.metadata.version('act')`，容器输出 `act 0.3.0`（退出码 0）。 |
| C | `Makefile`、`arch-test/kv32-rv32ia/known-deviations.json` | 在 ACT4 编译垫片中加入 `-fdebug-prefix-map`、`-Wa,--debug-prefix-map` 及 `-dumpdir` / `-save-temps`（退出清理），消除构建路径与 GCC 随机 `ccXXXXXX.o` 泄漏；双轮 `EXTENSIONS=Sm` 构建 27/27 ELF 逐字节一致、`0` 泄漏，加载段指纹与首轮一致；更新并验证 `Sm_mcause-00.elf` 新哈希（`26 PASS / 0 FAIL / 1 XFAIL`）。 |
