module kv32_commit_tb;
  import kv32_pkg::*;

  localparam logic [31:0] HANDLER = MTVEC_RESET + 32'h40;
  localparam logic [31:0] DATA_ADDR = RAM_BASE + 32'h400;
  logic clk, rst;
  logic irq_meip, irq_msip, irq_mtip;
  logic in_valid, in_ready, operands_ready, redirect_valid, rd_write;
  logic [31:0] redirect_pc, rd_data;
  logic [4:0] rd_addr;
  ex_cm_t in_payload;
  logic pma_valid, pma_allow, req_valid, req_ready, rsp_valid, rsp_ready, atomic_lock;
  pma_req_t pma, off_pma;
  mem_req_t req, off_req;
  mem_rsp_t rsp;
  logic event_valid, off_event_valid;
  trace_t trace, off_trace;
  logic off_in_ready, off_operands_ready, off_redirect_valid, off_rd_write;
  logic [31:0] off_redirect_pc, off_rd_data;
  logic [4:0] off_rd_addr;
  logic off_pma_valid, off_req_valid, off_rsp_ready, off_atomic_lock;

  kv32_commit dut (.*);
  kv32_commit #(.TRACE_EN(1'b0)) trace_off (
    .clk, .rst, .irq_meip, .irq_msip, .irq_mtip, .in_valid, .in_payload,
    .in_ready(off_in_ready), .operands_ready(off_operands_ready),
    .redirect_valid(off_redirect_valid), .redirect_pc(off_redirect_pc),
    .rd_write(off_rd_write), .rd_addr(off_rd_addr), .rd_data(off_rd_data),
    .pma_valid(off_pma_valid), .pma(off_pma), .pma_allow,
    .req_valid(off_req_valid), .req_ready, .req(off_req), .rsp_valid, .rsp_ready(off_rsp_ready), .rsp,
    .atomic_lock(off_atomic_lock), .event_valid(off_event_valid), .trace(off_trace)
  );

  logic [31:0] pc, status, saved_pc, cause, tval;
  logic [63:0] order_num;
  int cycle_num, commands, results, requests, responses;
  string scenario;

  // Expectations are supplied before the edge, including full M1 trace
  // records (so unused fields are checked too). Only the TB advances its model.
  task automatic step(input bit has_event = 0, input trace_t want = '0,
                      input bit has_redirect = 0);
    #1;
    if ({in_ready, operands_ready, redirect_valid, redirect_pc, rd_write, rd_addr, rd_data,
         pma_valid, req_valid, rsp_ready, atomic_lock} !==
        {off_in_ready, off_operands_ready, off_redirect_valid, off_redirect_pc,
         off_rd_write, off_rd_addr, off_rd_data, off_pma_valid, off_req_valid,
         off_rsp_ready, off_atomic_lock} || (pma_valid && pma !== off_pma) ||
        (req_valid && req !== off_req))
      $fatal(1, "%s cycle %0d: TRACE_EN changed a functional output", scenario, cycle_num);
    if (dut.retire !== (has_event && want.kind == EVENT_RETIRE) ||
        dut.trap_entry !== (has_event && want.kind != EVENT_RETIRE) ||
        {rd_write, rd_addr, rd_data} !== {want.rd_write, want.rd_addr, want.rd_data} ||
        redirect_valid !== has_redirect || dut.reservation_clear !== has_redirect ||
        (has_redirect && redirect_pc !== want.pc_after) || (has_event && in_ready))
      $fatal(1, "%s cycle %0d: wrong action or acceptance on event edge", scenario, cycle_num);
    if (dut.cmd_fire) ++commands;
    if (dut.result_fire) ++results;
    if (req_valid && req_ready) ++requests;
    if (rsp_valid && rsp_ready) ++responses;
    clk = 1'b1;
    #1;
    if (event_valid !== has_event || off_event_valid !== has_event ||
        trace !== want || off_trace !== '0)
      $fatal(1, "%s cycle %0d: wrong registered event (valid %b/%b, got %h, expected %h)",
             scenario, cycle_num, event_valid, has_event, trace, want);
    if (has_event) begin
      pc = want.pc_after;
      ++order_num;
    end
    if (dut.arch_pc_q !== pc || trace_off.arch_pc_q !== pc)
      $fatal(1, "%s cycle %0d: changed architectural PC without the expected event", scenario, cycle_num);
    clk = 1'b0;
    ++cycle_num;
  endtask

  task automatic reset_epoch;
    rst = 1'b1;
    pc = RESET_PC;
    status = 32'h1800;
    saved_pc = 0;
    cause = 0;
    tval = 0;
    order_num = 0;
    repeat (2) step();
    rst = 1'b0;
    irq_meip = 1'b0;
    irq_msip = 1'b0;
    irq_mtip = 1'b0;
    rsp_valid = 1'b0;
    rsp = '0;
    req_ready = 1'b0;
    pma_allow = 1'b1;
    in_valid = 1'b0;
    in_payload = '1;
  endtask

  function automatic ex_cm_t insn(input logic [31:0] raw, input logic [31:0] next_pc,
                                  input commit_op_t op = CM_OP_NORMAL);
    ex_cm_t p = '0;
    p.pc = pc;
    p.next_pc = next_pc;
    p.raw_inst = raw;
    p.inst_valid = 1'b1;
    p.op = op;
    return p;
  endfunction

  function automatic trace_t event_base(input event_kind_t kind, input logic [31:0] next_pc,
                                        input ex_cm_t unused_desc = '0);
    trace_t e = '0;
    e.kind = kind;
    e.order = order_num;
    e.pc_before = pc;
    e.pc_after = next_pc;
    e.mstatus = status;
    e.mepc = saved_pc;
    e.mcause = cause;
    e.mtval = tval;
    // Only the instruction identity and sources are read from the descriptor.
    if (kind != EVENT_INTERRUPT && unused_desc.inst_valid) begin
      e.insn_valid = 1'b1;
      e.insn = unused_desc.raw_inst;
      {e.rs1_addr, e.rs2_addr, e.rs1_data, e.rs2_data} =
        {unused_desc.rs1_addr, unused_desc.rs2_addr, unused_desc.rs1_data, unused_desc.rs2_data};
      if (unused_desc.op == CM_OP_LSU && !unused_desc.exception.valid) begin
        e.mem_valid = 1'b1;
        e.mem_addr = unused_desc.lsu.addr;
        e.mem_kind = unused_desc.lsu.kind;
      end
    end
    if (kind != EVENT_RETIRE) begin
      e.trap_cause = cause;
      e.trap_tval = tval;
    end
    return e;
  endfunction

  function automatic trace_t writeback(input trace_t base, input logic [4:0] rd,
                                        input logic [31:0] data);
    trace_t e = base;
    if (rd != 0) begin
      e.rd_write = 1'b1;
      e.rd_addr = rd;
      e.rd_data = data;
    end
    return e;
  endfunction

  task automatic launch(input ex_cm_t p);
    in_payload = p;
    in_valid = 1'b1;
    #1;
    if (!in_ready || !operands_ready) $fatal(1, "%s: expected Commit to accept input", scenario);
    step();
    in_valid = 1'b0;
    in_payload = '1; // All later actions must use the held payload, not live inputs.
  endtask

  task automatic enter_trap(input logic [31:0] vector, input logic [31:0] new_cause,
                             input logic [31:0] new_tval = 0, input ex_cm_t p = '0);
    status = 32'h1800 | ((status & 32'h8) << 4);
    saved_pc = pc;
    cause = new_cause;
    tval = new_tval;
    step(1, event_base(new_cause[31] ? EVENT_INTERRUPT : EVENT_EXCEPTION, vector, p), 1);
  endtask

  task automatic select_irq;
    #1;
    if (!operands_ready || in_ready) $fatal(1, "%s: IRQ must block acceptance but not operands", scenario);
    step(); // Selection is not an event or redirect.
  endtask

  function automatic ex_cm_t csr_insn(input logic [11:0] addr, input logic [2:0] funct3,
                                      input logic [4:0] source_index, rd, input logic [31:0] src);
    ex_cm_t p = insn({addr, source_index, funct3, rd, 7'h73}, pc + 4, CM_OP_CSR);
    case (funct3[1:0])
      2'b01: p.csr.op = CSR_WRITE;
      2'b10: p.csr.op = CSR_SET;
      default: p.csr.op = CSR_CLEAR;
    endcase
    p.csr.addr = addr;
    p.csr.read_en = (p.csr.op != CSR_WRITE) || rd != 0;
    p.csr.write_en = (p.csr.op == CSR_WRITE) || source_index != 0;
    p.csr.src = src;
    if (!funct3[2]) begin
      p.rs1_addr = source_index;
      p.rs1_data = src;
    end
    p.rd_write = 1'b1;
    p.rd_addr = rd;
    return p;
  endfunction

  task automatic csr_ok(input ex_cm_t p, input logic [31:0] old_value, new_value);
    trace_t e;
    launch(p);
    if (p.csr.write_en && p.csr.addr == 12'h300) status = new_value;
    if (p.csr.write_en && p.csr.addr == 12'h341) saved_pc = new_value;
    e = event_base(EVENT_RETIRE, p.next_pc, p);
    if (p.csr.read_en) e = writeback(e, p.rd_addr, old_value);
    e.csr_valid = 1'b1;
    e.csr_addr = p.csr.addr;
    e.csr_read = p.csr.read_en;
    e.csr_write = p.csr.write_en;
    e.csr_rdata = p.csr.read_en ? old_value : 0;
    e.csr_wdata = p.csr.write_en ? new_value : 0;
    step(1, e);
  endtask

  task automatic csrw(input logic [11:0] addr, input logic [31:0] src, normalized);
    csr_ok(csr_insn(addr, 3'b001, 5'd5, 5'd0, src), 0, normalized);
  endtask

  task automatic csrr(input logic [11:0] addr, input logic [31:0] value);
    csr_ok(csr_insn(addr, 3'b010, 5'd0, 5'd6, 0), value, 0);
  endtask

  task automatic mret;
    ex_cm_t p = insn(32'h30200073, pc + 4, CM_OP_MRET);
    launch(p);
    status = 32'h1880 | ((status & 32'h80) >> 4);
    step(1, event_base(EVENT_RETIRE, saved_pc, p), 1);
  endtask

  task automatic setup_irq(input bit enable_global = 1);
    csrw(12'h305, HANDLER | 32'd3, HANDLER);
    csrw(12'h304, '1, 32'h888);
    if (enable_global) csrw(12'h300, 32'h8, 32'h1808);
  endtask

  function automatic ex_cm_t memory_insn(input logic [31:0] raw, input pma_kind_t kind,
                                         input logic [31:0] addr, input logic [1:0] size,
                                         input logic [4:0] rd, input logic [31:0] store_data = 0);
    ex_cm_t p = insn(raw, pc + 4, CM_OP_LSU);
    p.lsu = '{kind: kind, addr: addr, size: size, store_data: store_data,
              amo_op: AMO_ADD, default: '0};
    p.rd_write = kind != PMA_STORE;
    p.rd_addr = rd;
    p.rs1_addr = 5'd1;
    p.rs1_data = addr;
    if (kind inside {PMA_STORE, PMA_SC, PMA_AMO}) begin
      p.rs2_addr = 5'd2;
      p.rs2_data = store_data;
    end
    return p;
  endfunction

  task automatic lsu_check(input ex_cm_t p);
    int before_cmd = commands;
    launch(p);
    step(); // Command handshake.
    #1;
    if (commands != before_cmd + 1 || !pma_valid ||
        pma !== pma_req_t'{addr: p.lsu.addr, size: p.lsu.size, kind: p.lsu.kind})
      $fatal(1, "%s: wrong command count or PMA query", scenario);
  endtask

  task automatic accept_req(input mem_req_t want, input bit locked = 0, input int stalls = 0);
    req_ready = 1'b0;
    for (int i = 0; i <= stalls; ++i) begin
      #1;
      if (!req_valid || req !== want || atomic_lock !== locked)
        $fatal(1, "%s: incorrect request or atomic lock", scenario);
      req_ready = (i == stalls);
      step();
    end
    req_ready = 1'b0;
  endtask

  task automatic reply(input logic [31:0] data, input bit error, input bit locked = 0,
                       input bit retires = 0, input trace_t want = '0);
    rsp_valid = 1'b1;
    rsp = '{rdata: data, error: error};
    #1;
    if (!rsp_ready || atomic_lock !== locked)
      $fatal(1, "%s: incorrect response readiness or atomic lock", scenario);
    step(retires, want);
    rsp_valid = 1'b0;
    rsp = '0;
  endtask

  initial begin : directed
    ex_cm_t p, younger;
    trace_t e;
    int req_base, rsp_base, cmd_base, result_base;
    reset_epoch();

    scenario = "single slot, original compressed encoding, FENCE and WFI";
    p = insn(32'h0085, pc + 2); // C.ADDI x1,1
    p.rs1_addr = 1;
    p.rd_write = 1;
    p.rd_addr = 1;
    p.rd_data = 1;
    launch(p);
    younger = insn(32'h00708113, p.next_pc + 4); // ADDI x2,x1,7
    younger.pc = p.next_pc;
    younger.rs1_addr = 1;
    younger.rs1_data = 1;
    younger.rd_write = 1;
    younger.rd_addr = 2;
    younger.rd_data = 8;
    in_valid = 1;
    in_payload = younger;
    step(1, writeback(event_base(EVENT_RETIRE, p.next_pc, p), 1, 1));
    launch(younger);
    step(1, writeback(event_base(EVENT_RETIRE, younger.next_pc, younger), 2, 8));
    p = insn(32'h0000000f, pc + 4, CM_OP_FENCE);
    launch(p);
    step(1, event_base(EVENT_RETIRE, p.next_pc, p));
    p = insn(32'h10500073, pc + 4); // WFI
    launch(p);
    step(1, event_base(EVENT_RETIRE, p.next_pc, p));
    if (commands != 0 || requests != 0) $fatal(1, "Non-memory instructions used LSU");
    $display("PASS: %s", scenario);

    scenario = "CSR intents, all six descriptors, WARL and faults";
    csrw(12'h340, 32'h11223344, 32'h11223344);
    csr_ok(csr_insn(12'h340, 3'b010, 5'd5, 5'd5, 1), 32'h11223344, 32'h11223345);
    csr_ok(csr_insn(12'h340, 3'b011, 5'd7, 5'd6, 4), 32'h11223345, 32'h11223341);
    csr_ok(csr_insn(12'h340, 3'b101, 5'd31, 5'd6, 31), 32'h11223341, 31);
    csr_ok(csr_insn(12'h340, 3'b110, 5'd0, 5'd6, 0), 31, 0);
    csr_ok(csr_insn(12'h340, 3'b111, 5'd3, 5'd6, 3), 31, 28);
    csrr(12'h340, 28);
    csr_ok(csr_insn(12'h301, 3'b001, 5'd5, 5'd6, 0), 32'h40000105, 32'h40000105);
    csrr(12'hf14, 0);
    p = csr_insn(12'hf14, 3'b010, 5'd2, 5'd6, 0); // Nonzero rs1 index but value zero.
    launch(p);
    step();
    enter_trap(MTVEC_RESET, 2, 0, p);
    p = csr_insn(12'h7c0, 3'b001, 5'd5, 5'd0, 4); // Unmapped writable-range address.
    launch(p);
    step();
    enter_trap(MTVEC_RESET, 2, 0, p);
    csrr(12'h340, 28);
    $display("PASS: %s", scenario);

    scenario = "ECALL, C.EBREAK, second-half fetch fault and reset during pending Trap";
    p = insn(32'h00000073, pc + 4);
    p.exception = '{valid: 1, cause: 4'd11, tval: 0};
    launch(p);
    step();
    enter_trap(MTVEC_RESET, 11, 0, p);
    p = insn(32'h9002, pc + 2);
    p.exception = '{valid: 1, cause: 4'd3, tval: 0};
    launch(p);
    step();
    enter_trap(MTVEC_RESET, 3, 0, p);
    p = insn(32'hffff, pc + 4);
    p.inst_valid = 0;
    p.exception = '{valid: 1, cause: 4'd1, tval: pc + 2};
    launch(p);
    step();
    enter_trap(MTVEC_RESET, 1, p.pc + 2, p);
    launch(p);
    step();
    reset_epoch();
    $display("PASS: %s", scenario);

    scenario = "counter pre-edge reads, carry suppression, old inhibit bits";
    csrr(12'hb00, 1);
    csrw(12'h320, 5, 5);
    csrr(12'hb00, 4);
    csrr(12'hb02, 2);
    csrw(12'hb00, 32'hfffffffc, 32'hfffffffc);
    csrw(12'hb80, 32'h12, 32'h12);
    csrw(12'hb02, '1, '1);
    csrw(12'hb82, 32'h56, 32'h56);
    csrw(12'h320, 0, 0);
    csrr(12'hb00, 32'hfffffffd);
    csrw(12'hb80, 32'h99, 32'h99);
    if (dut.u_csr.mcycle_q !== 64'h00000099_ffffffff)
      $fatal(1, "mcycleh write did not suppress carry and preserve low half");
    csrr(12'hb80, 32'h9a);
    csrr(12'hb82, 32'h57);
    csrw(12'hb02, '1, '1);
    csrw(12'hb82, 32'h22, 32'h22);
    csrr(12'hb02, '1);
    csrr(12'hb82, 32'h23);
    $display("PASS: %s", scenario);

    scenario = "IRQ on CSR enable, precise priority, MRET and immediate re-entry";
    reset_epoch();
    setup_irq(0);
    irq_meip = 1;
    irq_msip = 1;
    irq_mtip = 1;
    csrw(12'h300, 32'h8, 32'h1808);
    in_valid = 1;
    in_payload = insn(32'hffffffff, pc + 4);
    in_payload.exception = '{valid: 1, cause: 4'd2, tval: 0};
    select_irq(); // Idle IRQ wins over even a valid synchronous exception input.
    irq_meip = 0; // Selection must be latched, not recomputed in the Trap state.
    enter_trap(HANDLER, 32'h8000000b);
    in_valid = 0;
    csrw(12'h341, RESET_PC + 32'h63, RESET_PC + 32'h62);
    mret();
    select_irq(); // Software wins over timer; no EXU input is required.
    enter_trap(HANDLER, 32'h80000003);
    irq_msip = 0;
    mret();
    select_irq();
    enter_trap(HANDLER, 32'h80000007);
    $display("PASS: %s", scenario);

    scenario = "jump target is IRQ EPC; younger Store stays unissued";
    reset_epoch();
    setup_irq();
    p = insn(32'h040000ef, pc + 32'h40); // JAL x1,+64
    p.rd_write = 1;
    p.rd_addr = 1;
    p.rd_data = pc + 4;
    launch(p);
    irq_meip = 1;
    younger = memory_insn(32'h0020a023, PMA_STORE, DATA_ADDR, 2, 0, 32'h11223344);
    younger.pc = p.next_pc;
    younger.next_pc = p.next_pc + 4;
    in_payload = younger;
    in_valid = 1;
    step(1, writeback(event_base(EVENT_RETIRE, p.next_pc, p), 1, p.rd_data));
    select_irq();
    enter_trap(HANDLER, 32'h8000000b);
    if (commands != 0 || requests != 0) $fatal(1, "Younger store obtained LSU access");
    $display("PASS: %s", scenario);

    scenario = "delayed Load success versus IRQ; D06 retires on response";
    reset_epoch();
    setup_irq();
    p = memory_insn(32'h00008303, PMA_LOAD, DATA_ADDR + 2, 0, 6);
    lsu_check(p);
    step(); // PMA accepted.
    accept_req(mem_req_t'{addr: DATA_ADDR + 2, size: 0, default: '0}, 0, 5);
    irq_meip = 1;
    in_payload = younger;
    in_payload.pc = p.next_pc;
    in_valid = 1;
    repeat (10) begin
      step();
      if (in_ready || operands_ready) $fatal(1, "Waiting Load opened the Commit slot");
    end
    e = writeback(event_base(EVENT_RETIRE, p.next_pc, p), 6, 32'hffffff80);
    e.mem_rmask = 4'h4;
    e.mem_rdata = 32'h00800000;
    reply(32'h5a8034d2, 0, 0, 1, e);
    select_irq();
    enter_trap(HANDLER, 32'h8000000b);
    if (commands != 1 || results != 1 || requests != 1 || responses != 1)
      $fatal(1, "Delayed Load or rejected younger Store violated handshake accounting");
    $display("PASS: %s", scenario);

    scenario = "Load bus error beats a pending IRQ, then MRET re-enters";
    reset_epoch();
    setup_irq();
    p = memory_insn(32'h0000a303, PMA_LOAD, DATA_ADDR, 2, 6);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0});
    irq_msip = 1;
    reply(32'hdeadbeef, 1);
    enter_trap(HANDLER, 5, DATA_ADDR, p);
    csrr(12'hb02, 3); // Only the three setup CSRs retired; neither failed Load nor Trap did.
    mret();
    select_irq();
    enter_trap(HANDLER, 32'h80000003);
    if (commands != 2 || results != 2 || requests != 2 || responses != 2)
      $fatal(1, "Failed Load violated handshake accounting");
    $display("PASS: %s", scenario);

    scenario = "Store bus-lane trace, Load to x0, and PMA fault without a request";
    reset_epoch();
    p = memory_insn(32'h00208023, PMA_STORE, DATA_ADDR + 1, 0, 0, 32'h12345678);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR + 1, size: 0, write: 1, wstrb: 4'h2,
                 wdata: 32'h34567800, instr: 0});
    e = event_base(EVENT_RETIRE, p.next_pc, p);
    e.mem_wmask = 4'h2;
    e.mem_wdata = 32'h00007800;
    reply(0, 0, 0, 1, e);
    p = memory_insn(32'h0000a003, PMA_LOAD, DATA_ADDR, 2, 0);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0});
    e = event_base(EVENT_RETIRE, p.next_pc, p);
    e.mem_rmask = 4'hf;
    e.mem_rdata = 32'h12345678;
    reply(32'h12345678, 0, 0, 1, e);
    req_base = requests;
    pma_allow = 0;
    p = memory_insn(32'h0020a023, PMA_STORE, DATA_ADDR, 2, 0, '1);
    lsu_check(p);
    step();
    enter_trap(MTVEC_RESET, 7, DATA_ADDR, p);
    if (requests != req_base) $fatal(1, "PMA denied Store issued a request");
    $display("PASS: %s", scenario);

    scenario = "AMO final-response retirement and faults; LR/MRET/failed SC";
    reset_epoch();
    p = memory_insn(32'h0020a32f, PMA_AMO, DATA_ADDR, 2, 6, 7);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0}, 1);
    reply(32'd10, 0, 1);
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, write: 1, wstrb: 4'hf, wdata: 17, instr: 0}, 1, 2);
    e = writeback(event_base(EVENT_RETIRE, p.next_pc, p), 6, 10);
    {e.mem_rmask, e.mem_wmask, e.mem_rdata, e.mem_wdata} = {4'hf, 4'hf, 32'd10, 32'd17};
    reply(0, 0, 1, 1, e);
    for (int phase = 0; phase < 2; ++phase) begin
      p = memory_insn(32'h0020a32f, PMA_AMO, DATA_ADDR, 2, 6, 7);
      lsu_check(p);
      step();
      accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0}, 1);
      if (phase == 1) begin
        reply(32'd10, 0, 1);
        accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, write: 1, wstrb: 4'hf, wdata: 17, instr: 0}, 1);
      end
      reply(32'hdeadbeef, 1, 1);
      enter_trap(MTVEC_RESET, 7, DATA_ADDR, p);
    end
    p = memory_insn(32'h1000a32f, PMA_LR, DATA_ADDR, 2, 6);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0});
    e = writeback(event_base(EVENT_RETIRE, p.next_pc, p), 6, 17);
    e.mem_rmask = 4'hf;
    e.mem_rdata = 17;
    reply(17, 0, 0, 1, e);
    mret();
    req_base = requests;
    p = memory_insn(32'h1820a32f, PMA_SC, DATA_ADDR, 2, 6, 32'h13579bdf);
    lsu_check(p);
    step(1, writeback(event_base(EVENT_RETIRE, p.next_pc, p), 6, 1));
    if (requests != req_base) $fatal(1, "SC after MRET issued a request");
    $display("PASS: %s", scenario);

    scenario = "reset on a pending memory response suppresses retirement and stale state";
    cmd_base = commands;
    result_base = results;
    req_base = requests;
    rsp_base = responses;
    p = memory_insn(32'h0000a303, PMA_LOAD, DATA_ADDR, 2, 6);
    lsu_check(p);
    step();
    accept_req(mem_req_t'{addr: DATA_ADDR, size: 2, default: '0});
    rsp_valid = 1;
    rsp = '{rdata: 32'hdeadbeef, error: 0};
    reset_epoch();
    p = insn(32'h00000013, pc + 4);
    p.rd_write = 1; // x0 suppresses writeback even with a nonzero candidate.
    p.rd_data = '1;
    launch(p);
    step(1, event_base(EVENT_RETIRE, p.next_pc, p));
    step();
    if (commands != cmd_base + 1 || results != result_base ||
        requests != req_base + 1 || responses != rsp_base)
      $fatal(1, "Reset leaked a handshake or replayed the canceled operation");
    $display("PASS: %s", scenario);
    $display("kv32_commit_tb PASS: %0d tested cycles with TRACE_EN=1 and TRACE_EN=0", cycle_num);
    $finish;
  end
endmodule
