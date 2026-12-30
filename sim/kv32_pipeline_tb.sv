module kv32_pipeline_tb;
  import kv32_pkg::*;

  localparam logic [31:0] JAL_PC = RESET_PC + 20;
  localparam logic [31:0] FALLTHROUGH = JAL_PC + 4;
  localparam logic [31:0] TARGET = RESET_PC + 'h40;
  localparam logic [31:0] STALE_PC = TARGET + 4;
  localparam logic [31:0] STORE_ADDR = RESET_PC + 'h84;
  localparam logic [31:0] DENIED_STORE_ADDR = RESET_PC + 'h40000084;
  localparam logic [31:0] JAL = 32'h02c002ef;          // jal x5, TARGET
  localparam logic [31:0] TARGET_SW = 32'h0800a223;    // sw x0, 132(x1)
  localparam logic [31:0] READ_MEPC = 32'h34102373;    // csrr x6, mepc
  localparam logic [31:0] SKIP_STORE = 32'h00430313;   // addi x6, x6, 4
  localparam logic [31:0] WRITE_MEPC = 32'h34131073;   // csrw mepc, x6
  localparam logic [31:0] MRET = 32'h30200073;
  localparam logic [31:0] RESUMED = 32'h05d00393;      // addi x7, x0, 93
  localparam logic [31:0] MEIP_CAUSE = 32'h8000000b;

  logic clk, rst, irq_meip;
  logic ram_req_valid, ram_req_ready, ram_rsp_valid, ram_rsp_ready;
  mem_req_t ram_req, mon_req;
  mem_rsp_t ram_rsp, unused_mon_rsp;
  logic mon_req_valid, unused_mon_req_ready, unused_mon_rsp_valid, unused_mon_rsp_ready;
  logic unused_uart_tx, event_valid;
  trace_t trace;

  logic pending, inject_error, stale_drained, dual_pma_case;
  logic [31:0] pending_addr;
  int unsigned cycle, stale_req_cycle, trap_cycle, stale_rsp_cycle, isr_fetch_cycle;

  kv32_platform dut (
    .clk, .rst, .irq_meip, .ram_req_valid, .ram_req_ready, .ram_req,
    .ram_rsp_valid, .ram_rsp_ready, .ram_rsp, .mon_req_valid, .mon_req,
    .mon_req_ready(unused_mon_req_ready), .mon_rsp_valid(unused_mon_rsp_valid),
    .mon_rsp_ready(unused_mon_rsp_ready), .mon_rsp(unused_mon_rsp),
    .uart_tx(unused_uart_tx), .event_valid, .trace
  );

  always #5 clk <= ~clk;

  function automatic logic [31:0] program_word(input logic [31:0] addr);
    case (addr)
      RESET_PC:          return dual_pma_case ? 32'h40000097 : 32'h00000097; // auipc x1
      RESET_PC + 4:      return 32'h00100113; // addi x2, x0, 1
      RESET_PC + 8:      return 32'h00b11113; // slli x2, x2, 11
      RESET_PC + 12:     return 32'h30411073; // csrw mie, x2
      RESET_PC + 16:     return 32'h30046073; // csrsi mstatus, 8
      JAL_PC:            return JAL;
      FALLTHROUGH:       return 32'h0800a023; // sw x0, 128(x1)
      TARGET:            return TARGET_SW;
      STALE_PC:          return RESUMED;
      MTVEC_RESET:       return READ_MEPC;
      MTVEC_RESET + 4:   return SKIP_STORE;
      MTVEC_RESET + 8:   return WRITE_MEPC;
      MTVEC_RESET + 12:  return MRET;
      default:           return 32'h00000013; // nop
    endcase
  endfunction

  // Time the first STALE_PC response to coincide with the control or PMA edge being tested.
  assign ram_req_ready = !rst;
  assign ram_rsp_valid = !rst && pending &&
                         (pending_addr != STALE_PC || stale_drained || inject_error ||
                          (dual_pma_case && dut.data_pma_valid));
  assign ram_rsp = '{rdata: program_word(pending_addr & 32'hffff_fffc),
                     error: pending_addr == STALE_PC && !stale_drained && inject_error};

  always @(posedge clk) begin
    if (rst) begin
      assert (!ram_req_valid && !ram_rsp_ready && !event_valid && trace == '0)
        else $fatal(1, "Platform exposed a transfer or event during reset");
      pending <= 0;
      pending_addr <= '0;
      stale_drained <= 0;
      cycle <= 1;
      stale_req_cycle <= 0;
      trap_cycle <= 0;
      stale_rsp_cycle <= 0;
      isr_fetch_cycle <= 0;
    end else begin
      cycle <= cycle + 1;
      assert (!dut.core.lsu_req_valid && (!mon_req_valid || (mon_req.instr && !mon_req.write)))
        else $fatal(1, "Wrong-path data request at %08x", mon_req.addr);
      assert (!event_valid || trace.kind != EVENT_EXCEPTION ||
              (dual_pma_case && trace.pc_before == TARGET && trace.trap_cause == 7))
        else $fatal(1, "Unexpected exception at %08x: cause=%08x tval=%08x",
                    trace.pc_before, trace.trap_cause, trace.trap_tval);
      assert (!pending || !mon_req_valid)
        else $fatal(1, "New request issued before pending fetch %08x drained", pending_addr);
      if (ram_req_valid && ram_req_ready) begin
        assert (mon_req_valid && mon_req == ram_req && ram_req.instr && !ram_req.write &&
                ram_req.size == 2'd1 && ram_req.wstrb == 0)
          else $fatal(1, "Unexpected RAM request at %08x", ram_req.addr);
        pending <= 1;
        pending_addr <= ram_req.addr;
        if (ram_req.addr == STALE_PC && !stale_drained) stale_req_cycle <= cycle;
        if (stale_drained && isr_fetch_cycle == 0) begin
          assert (ram_req.addr == MTVEC_RESET && cycle > stale_rsp_cycle)
            else $fatal(1, "Expected ISR fetch after stale response, got %08x", ram_req.addr);
          isr_fetch_cycle <= cycle;
        end
      end
      if (ram_rsp_valid && ram_rsp_ready) begin
        pending <= 0;
        if (ram_rsp.error) begin
          assert (dut.core.ifu_rsp_valid && dut.core.ifu_rsp_ready && !dut.core.lsu_rsp_valid)
            else $fatal(1, "Stale RAM error did not drain to its fetch owner");
          stale_drained <= 1;
          stale_rsp_cycle <= cycle;
        end else if (dual_pma_case && pending_addr == STALE_PC) begin
          assert (dut.if_pma_valid && dut.if_pma_allow && dut.if_pma.addr == STALE_PC + 2 &&
                  dut.if_pma.kind == PMA_FETCH && dut.data_pma_valid && !dut.data_pma_allow &&
                  dut.data_pma.addr == DENIED_STORE_ADDR && dut.data_pma.kind == PMA_STORE)
            else $fatal(1, "Simultaneous PMA queries did not independently allow fetch and deny store");
          stale_rsp_cycle <= cycle;
        end
      end
      if (dut.core.commit_stage.trap_entry) begin
        if (dual_pma_case) begin
          assert (dut.core.commit_stage.exception_entry && trap_cycle == 0 && stale_rsp_cycle + 1 == cycle)
            else $fatal(1, "Denied store must trap one edge after the simultaneous PMA queries");
        end else begin
          assert (dut.core.commit_stage.interrupt_entry && trap_cycle == 0 && pending &&
                  pending_addr == STALE_PC && stale_req_cycle != 0 && stale_req_cycle < cycle)
            else $fatal(1, "Expected only the IRQ trap, with an older fetch still pending");
        end
        trap_cycle <= cycle;
      end
    end
  end

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  task automatic next_event();
    do tick(); while (!event_valid);
  endtask

  task automatic expect_retire(input logic [63:0] order, input logic [31:0] pc, insn, next_pc);
    assert (event_valid && trace.kind == EVENT_RETIRE && trace.order == order &&
            trace.pc_before == pc && trace.pc_after == next_pc && trace.insn_valid &&
            trace.insn == insn && !trace.mem_valid)
      else $fatal(1, "Expected retirement #%0d at %08x, got kind=%0d order=%0d pc=%08x insn=%08x",
                  order, pc, trace.kind, trace.order, trace.pc_before, trace.insn);
  endtask

  task automatic run_case(input bit same_edge);
    rst = 1;
    irq_meip = 0;
    inject_error = 0;
    repeat (3) tick();
    rst = 0;

    // Observe JAL retire before arming IRQ, then wait for a real Store at EX/CM.
    do next_event(); while (trace.pc_before != JAL_PC);
    expect_retire(5, JAL_PC, JAL, TARGET);
    assert (trace.rd_write && trace.rd_addr == 5 && trace.rd_data == FALLTHROUGH)
      else $fatal(1, "JAL link did not contain the fall-through address");
    do begin
      tick();
      assert (!event_valid) else $fatal(1, "Unexpected event before IRQ arm");
    end while (stale_req_cycle == 0);
    assert (pending && pending_addr == STALE_PC && !ram_rsp_valid &&
            dut.core.ex_cm_valid && dut.core.ex_cm_ready && dut.core.ex_cm.pc == TARGET &&
            dut.core.ex_cm.raw_inst == TARGET_SW && dut.core.ex_cm.op == CM_OP_LSU &&
            dut.core.ex_cm.lsu.kind == PMA_STORE && dut.core.ex_cm.lsu.addr == STORE_ADDR)
      else $fatal(1, "Did not reach idle Commit with the target Store and a pending younger fetch");

    irq_meip = 1;
    tick();
    assert (!event_valid && dut.core.commit_stage.trap_entry)
      else $fatal(1, "IRQ was not selected at the first idle boundary after assertion");
    inject_error = same_edge;
    tick();
    assert (event_valid && trace.order == 6 && trace.kind == EVENT_INTERRUPT &&
            trace.pc_before == TARGET && trace.pc_after == MTVEC_RESET && !trace.insn_valid &&
            trace.mepc == TARGET && trace.mcause == MEIP_CAUSE && trace.trap_cause == MEIP_CAUSE &&
            trace.mtval == 0 && trace.trap_tval == 0)
      else $fatal(1, "IRQ did not save the retired JAL target and enter the ISR precisely");
    irq_meip = 0;
    if (same_edge) begin
      assert (stale_drained && stale_rsp_cycle == trap_cycle && trap_cycle != 0)
        else $fatal(1, "Stale error did not handshake on the trap entry edge");
    end else begin
      repeat (4) begin
        tick();
        assert (!event_valid && pending && !ram_rsp_valid && !stale_drained)
          else $fatal(1, "Trap did not precede the held stale response");
      end
      inject_error = 1;
      tick();
      assert (!event_valid && stale_drained && stale_rsp_cycle == trap_cycle + 5)
        else $fatal(1, "Delayed stale error did not handshake five cycles after trap entry");
    end
    inject_error = 0;

    next_event();
    expect_retire(7, MTVEC_RESET, READ_MEPC, MTVEC_RESET + 4);
    assert (isr_fetch_cycle > stale_rsp_cycle && trace.rd_write &&
            trace.rd_addr == 6 && trace.rd_data == TARGET)
      else $fatal(1, "ISR did not fetch after drain and read the saved JAL target");
    next_event();
    expect_retire(8, MTVEC_RESET + 4, SKIP_STORE, MTVEC_RESET + 8);
    next_event();
    expect_retire(9, MTVEC_RESET + 8, WRITE_MEPC, MTVEC_RESET + 12);
    next_event();
    expect_retire(10, MTVEC_RESET + 12, MRET, STALE_PC);
    next_event();
    expect_retire(11, STALE_PC, RESUMED, STALE_PC + 4);
    assert (trace.rd_write && trace.rd_addr == 7 && trace.rd_data == 93)
      else $fatal(1, "Refetch of the stale address did not execute after MRET");

    $display("PASS %s: mepc=%08x stale_req=%0d trap=%0d stale_error=%0d isr_fetch=%0d; ISR/MRET completed, no data request",
             same_edge ? "same-edge" : "delayed", TARGET, stale_req_cycle, trap_cycle,
             stale_rsp_cycle, isr_fetch_cycle);
  endtask

  task automatic run_dual_pma();
    dual_pma_case = 1;
    rst = 1;
    repeat (3) tick();
    rst = 0;
    do next_event(); while (trace.pc_before != JAL_PC);
    expect_retire(5, JAL_PC, JAL, TARGET);
    next_event();
    assert (trace.order == 6 && trace.kind == EVENT_EXCEPTION && trace.pc_before == TARGET &&
            trace.pc_after == MTVEC_RESET && trace.insn_valid && trace.insn == TARGET_SW &&
            trace.trap_cause == 7 && trace.trap_tval == DENIED_STORE_ADDR && trace.mepc == TARGET &&
            trace.mem_valid && trace.mem_addr == DENIED_STORE_ADDR && trace.mem_wmask == 0 &&
            !trace.rd_write && stale_rsp_cycle != 0 && trap_cycle == stale_rsp_cycle + 1)
      else $fatal(1, "Concurrent PMA queries did not preserve the denied Store's precise trap");
    $display("PASS simultaneous PMA: fetch allowed, store %08x denied without data request", DENIED_STORE_ADDR);
  endtask

  initial begin
    dual_pma_case = 0;
    run_case(0);
    run_case(1);
    run_dual_pma();
    $display("kv32_pipeline_tb: 3 directed races passed");
    $finish;
  end

  initial begin
    #5000;
    $fatal(1, "Pipeline directed test timed out: cycle=%0d stale_req=%0d trap=%0d stale_rsp=%0d isr_fetch=%0d",
           cycle, stale_req_cycle, trap_cycle, stale_rsp_cycle, isr_fetch_cycle);
  end
endmodule
