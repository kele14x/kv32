"""Inventory the Gate G replay against a specific fresh baseline, without changing verdicts."""
import argparse
from collections import Counter
import json
from pathlib import Path

from kv32_provenance import ROOT, read_json, sha256, write_json


SIX_MMIO = {"load_uart_omitted", "store_uart_omitted", *(
    f"platform_uart_bad_busy_{op}" for op in ("sh", "lw", "sw", "sb"))}
TEN_IRQ = {"calibration_csr_counter_reset_pending_0_0", "calibration_csr_counter_reset_pending_13_29", *(
    f"{base}_{stall}" for base in ("csr_masks_0", "platform_irq_timer", "platform_irq_timer_future",
                                   "platform_platform_demo") for stall in ("zero", "stalled"))}
FOURTEEN_LRSC = {f"atomic_{case}_{stall}" for case in (
    "overlap_byte", "overlap_half", "overlap_byte_lane1", "overlap_byte_lane2", "trap_loss", "illegal_loss",
    "handler_lr") for stall in ("zero", "stalled")}
SIX_MCAUSE = {f"csr_masks_{index}_{stall}" for index in (4, 5, 6) for stall in ("zero", "stalled")}
TWO_MRET = {"atomic_mret_loss_zero", "atomic_mret_loss_stalled"}
RULES = (
    (SIX_MMIO, "MODEL_CONFIG", "M1 §3.1–3.2、§8.3；M2 §4.3.3",
     "UART 只允许 TXDATA 精确地址 SB/SW 及 STATUS 对齐 LW；忙状态不改变权限。",
     "平台权限表；run_tests.py 平台和 UART 忙期间非法访问用例"),
    (TEN_IRQ, "PLATFORM_INPUT", "M1 §8.1–8.2；M2 §5.2.1、§5.3.2",
     "mtimecmp 复位全 1；在 CM_IDLE 判定使能、pending 和优先级，下一沿才更新 Trap 状态；已接收故障不被抢占。",
     "run_tests.py 独立逐周期 IRQ 判定；Sail 原始与新启动配置的事件对照"),
    (FOURTEEN_LRSC, "MODEL_CONFIG", "M1 §9.2–9.3；M2 §4.3.4；A 2.1 Zalrsc、Machine ISA MRET",
     "KV32 字粒度；重叠本地写、Trap、MRET 清除；不重叠保留；SC 消耗且失败不写。ISA 对本 hart 普通写和 xRET 不要求与 KV32 相同的失效策略。",
     "run_tests.py 原子状态及事务 oracle；Sail 字粒度配置、实际日志以及 compare_case 独立 KV32 Reservation 重建"),
    (SIX_MCAUSE, "PERMITTED_DIFFERENCE", "M1 §7.1；M2 §5.4；Machine ISA mcause WLRL",
     "M-only 不支持同步原因 8；非法同步码读回 0，非法中断码保留 Interrupt 并读回 3；完整码而非低半字截断。",
     "run_tests.py csr_masks 和 mcause 完整位组合；ACT case 9/b_8；未新增豁免"),
    (TWO_MRET, "MODEL_CONFIG", "M1 §6.3、§7.1；M2 §5.4.3",
     "目标只支持 M 态，MPP 恒为 3，MRET 到 mepc、恢复 MIE 并清除 Reservation。",
     "Sail 启动使 MPP 规范化，保留非 M 事件检查；atomic_mret_loss 两种反压"),
)


def local(path):
    text = str(path)
    prefix = "/work/kv32/"
    return ROOT / text[len(prefix):] if text.startswith(prefix) else Path(text)


def status(row):
    return row.get("status", "unresolved").upper() if row else "未复现/无结果"


def index(rows, key):
    result = {row[key]: row for row in rows}
    if len(result) != len(rows):
        raise ValueError(f"duplicate {key}")
    return result


def observed(row):
    return {key: row[key] for key in ("status", "error", "mismatches", "first_incomparable", "exclusions",
                                      "termination_matched", "events_compared", "retirements_compared", "elf_sha256",
                                      "sail_trace", "sail_trace_sha256", "sail_startup_overlap", "sail_console",
                                      "sail_guest_initial", "sail_original_replay", "dut_events", "sail_events",
                                      "sail_bootstrap_steps", "normalizations", "command", "reason")
            if key in row}


def compare_rows(old, new, regressions):
    before, after = (index(report.get("cases", []), "name") for report in (old, new))
    names = set().union(*(rule[0] for rule in RULES), before, after)
    for name in sorted(names):
        first, final = before.get(name, {}), after.get(name, {})
        contract = next((rule[1:] for rule in RULES if name in rule[0]), None)
        if not contract and first.get("status") in (None, "pass", "skip") and final.get("status") in ("pass", "skip"):
            continue
        if contract:
            cause, spec, expect, control = contract
        else:
            observed_sources = (final or first).get("first_incomparable", {}).get("sources", [])
            cause = "PLATFORM_INPUT" if set(observed_sources) & {"mtime", "mip", "counter", "uart-status"} else "UNRESOLVED"
            spec, expect, control = ("M2 §8.3", "保持确定字段比较；有独立证据以前不接受未完成的后缀。",
                                     "test_sail_diff.py 每侧控制流、访存和共同终点的永久正负控")
        row = {"name": name, "primary_cause": cause, "spec": spec, "independent_expectation": expect,
               "controls": control, "before_status": status(first), "after_status": status(final),
               "before": observed(first), "after": observed(final)}
        for key, comparison in (("before", first), ("after", final)):
            if not comparison:
                continue
            fixture = regressions[key].get(name, {})
            dat = row[key]
            dat.update(dut_directory=fixture.get("directory"), dut_command=fixture.get("command"),
                       stimulus=fixture.get("invocation", {}).get("parameters"),
                       terminal_dut=fixture.get("summary", {}).get("tohost_value"))
            candidates = comparison.get("mismatches", [])
            event = candidates[0] if candidates else comparison.get("first_incomparable")
            dat["first_difference"] = event
            if event and type(event.get("event")) is int and fixture.get("directory"):
                path = local(fixture["directory"]) / "trace.jsonl"
                if path.is_file():
                    with path.open() as stream:
                        dat["first_difference_dut_event"] = next((json.loads(line) for i, line in enumerate(stream)
                                                                  if i == event["event"]), None)
            if event and comparison.get("sail_trace"):
                # In the old runner the first DUT instruction replaced the six-step prefix.
                offset = comparison.get("sail_bootstrap_steps", 0) - int(key == "before" and
                                                                         comparison.get("sail_bootstrap_steps", 0) > 0)
                path = local(comparison["sail_trace"])
                position = event.get("event")
                if path.is_file() and type(position) is int:
                    blocks = path.read_text().split("\n\n")
                    if 0 <= offset + position < len(blocks):
                        dat["first_difference_sail_step"] = blocks[offset + position]
        yield row


def sail_inventory(report):
    cases = report.get("cases", [])
    skip = Counter()
    skipped = []
    unselected = report.get("unselected", [])
    for r in cases:
        if r["status"] != "skip":
            continue
        directory = local(r["directory"])
        inv = read_json(directory / "summary.json")
        causes = [text for key, text in (("resets", "复位"), ("fault", "注入故障"), ("irq_start", "外部 IRQ"))
                  if inv.get(key) is not None and (key == "irq_start" or inv[key])]
        cause = "+".join(causes) or r["reason"]
        skip[cause] += 1
        skipped.append({"name": r["name"], "cause": cause, "directory": r["directory"],
                        "stimulus": {key: inv.get(key) for key in ("resets", "fault", "irq_start", "irq_end")}})
    return {"counts": {key: sum(r["status"] == key for r in cases)
                       for key in ("pass", "partial", "skip", "xfail", "fail", "blocked")},
            "unselected": dict(Counter(r["reason"] for r in unselected)), "unselected_cases": unselected,
            "skipped_by_stimulus": dict(skip), "skipped_cases": skipped,
            "early_by_first_source": dict(Counter("+".join(r["first_incomparable"]["sources"])
                                                  for r in cases if r.get("first_incomparable"))),
            "common_terminal_partial": sum(r["status"] == "partial" and r.get("termination_matched", False) for r in cases),
            "events_compared": report.get("events_compared"), "retirements_compared": report.get("retirements_compared")}


def linked_regression(report):
    if not report:
        return {}
    path = local(report["source_results"])
    if sha256(path) != report["source_results_sha256"]:
        raise ValueError("Sail source regression hash mismatch")
    return index(read_json(path)["cases"], "name")


def act_disposition(before, after):
    b, a = [index(report.get("tests", []), "test") for report in (before, after)]
    names = {"Sm_mcause-00.elf"} | {name for rows in (a, b) for name, row in rows.items() if row["status"] != "pass"}
    out = []
    for name in sorted(names):
        result = {"name": name, "primary_cause": "PERMITTED_DIFFERENCE" if name == "Sm_mcause-00.elf" else "UNRESOLVED",
                  "spec": "M1 §7.1 / RISC-V privileged mcause WLRL", "approved_waiver_change": False}
        for tag, rows, doc in (("before", b, before), ("after", a, after)):
            result[tag] = rows.get(name)
            if result[tag] and doc.get("input_manifest"):
                manifest = read_json(local(doc["input_manifest"]))
                result[tag + "_input"] = manifest.get("cases", {}).get(result[tag]["input_case"])
        out.append(result)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for arg in ("before-sail", "after-sail", "before-act", "after-act", "out"):
        ap.add_argument("--" + arg, type=Path, required=arg == "out")
    args = ap.parse_args()
    reports = {name: read_json(getattr(args, name)) if getattr(args, name) else {}
               for name in ("before_sail", "after_sail", "before_act", "after_act")}
    revisions = {key: {"path": str(getattr(args, key).resolve()), "sha256": sha256(getattr(args, key))}
                 for key in reports if getattr(args, key)}
    old, new = [reports[label + "_sail"] for label in ("before", "after")]
    regressions = {label: linked_regression(reports[label + "_sail"]) for label in ("before", "after")}
    write_json(args.out, {"inputs": revisions, "sail_inventory": {"before": sail_inventory(old), "after": sail_inventory(new)},
                          "sail": list(compare_rows(old, new, regressions)),
                          "act4": act_disposition(reports["before_act"], reports["after_act"])})


if __name__ == "__main__":
    main()
