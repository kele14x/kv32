module kv32_frontend_tb;
  import kv32_pkg::*;

  logic clk, rst, redirect_valid;
  logic [31:0] redirect_pc;
  logic pma_valid, pma_allow, platform_allow, deny_en;
  logic [31:0] deny_addr;
  pma_req_t pma;
  logic out_valid, out_ready;
  if_ex_t out_payload;
  logic ifu_req_valid, ifu_req_ready, ifu_rsp_valid, ifu_rsp_ready;
  logic lsu_req_valid, lsu_req_ready, lsu_rsp_valid, lsu_rsp_ready, lsu_lock;
  logic req_valid, req_ready, rsp_valid, rsp_ready;
  mem_req_t ifu_req, lsu_req, req;
  mem_rsp_t ifu_rsp, lsu_rsp, rsp;

  kv32_ifu u_ifu (
    .clk, .rst, .redirect_valid, .redirect_pc, .pma_valid, .pma, .pma_allow,
    .req_valid(ifu_req_valid), .req_ready(ifu_req_ready), .req(ifu_req),
    .rsp_valid(ifu_rsp_valid), .rsp_ready(ifu_rsp_ready), .rsp(ifu_rsp),
    .out_valid, .out_ready, .out_payload
  );
  kv32_pma u_pma (.valid(pma_valid), .query(pma), .allow(platform_allow));
  assign pma_allow = platform_allow && !(deny_en && pma.addr == deny_addr);
  kv32_mem_arbiter u_arbiter (.*);

  // Interface-only scoreboard: one captured request, its accept edge, then
  // its response to the recorded owner. Check each beat, not just total counts.
  typedef enum {EMPTY, CAPTURED, ACCEPTED} slot_t;
  slot_t slot;
  mem_req_t saved_req;
  bit saved_lsu;
  if_ex_t expected[$];
  logic [31:0] next_fetch;
  bit last_if, last_lsu, last_req, last_rsp, last_out, sampled_out_valid;
  int cycle, captures, accepts, returns, if_captures;
  int req_stalls, rsp_stalls, out_stalls, turnovers;
  int cases_passed;
  string scenario;

  task automatic check(input bit ok, input string message);
    if (!ok) $fatal(1, "%s cycle %0d: %s", scenario, cycle, message);
  endtask

  task automatic tick();
    bit grant, return_now, selected_ready;
    if_ex_t want;
    #1;
    cycle++;
    last_if = ifu_req_valid && ifu_req_ready;
    last_lsu = lsu_req_valid && lsu_req_ready;
    last_req = req_valid && req_ready;
    last_rsp = rsp_valid && rsp_ready;
    sampled_out_valid = out_valid;
    last_out = out_valid && out_ready;
    if (rst) begin
      check(!(req_valid || rsp_ready || ifu_req_valid || ifu_req_ready ||
              ifu_rsp_valid || ifu_rsp_ready || lsu_req_ready || lsu_rsp_valid ||
              out_valid || pma_valid), "handshake or PMA query during reset");
      slot = EMPTY;
      next_fetch = RESET_PC;
      expected.delete();
      captures = 0;
      accepts = 0;
      returns = 0;
      if_captures = 0;
      req_stalls = 0;
      rsp_stalls = 0;
      out_stalls = 0;
      turnovers = 0;
    end else begin
      selected_ready = saved_lsu ? lsu_rsp_ready : ifu_rsp_ready;
      return_now = slot == ACCEPTED && rsp_valid && selected_ready;
      grant = slot == EMPTY || return_now;
      check(req_valid == (slot == CAPTURED), "external request not registered or wrong lifetime");
      if (slot == CAPTURED)
        check(req === saved_req, "external request fields differ from captured request");
      check(rsp_ready == (slot == ACCEPTED && selected_ready), "wrong external response ready");
      check(ifu_rsp_ready == (slot != EMPTY && !saved_lsu), "IFU did not reserve response capacity");
      check(ifu_rsp_valid == (slot == ACCEPTED && rsp_valid && !saved_lsu) &&
            lsu_rsp_valid == (slot == ACCEPTED && rsp_valid && saved_lsu), "wrong response owner");
      if (ifu_rsp_valid) check(ifu_rsp === rsp, "IFU response payload corrupted");
      if (lsu_rsp_valid) check(lsu_rsp === rsp, "LSU response payload corrupted");
      check(lsu_req_ready == grant && ifu_req_ready == (grant && !lsu_req_valid && !lsu_lock),
            "incorrect slot availability, LSU priority, or lock");
      check(!(last_req && last_rsp), "external request and response both accepted");
      if (redirect_valid) begin
        check(!(out_valid || ifu_req_valid || pma_valid), "redirect did not mask old work");
        next_fetch = redirect_pc;
        expected.delete();
      end
      if (pma_valid)
        check(pma === pma_req_t'{addr: next_fetch, size: 2'd1, kind: PMA_FETCH}, "wrong fetch PMA query");
      if (ifu_req_valid)
        check(pma_valid && pma_allow &&
              ifu_req === mem_req_t'{addr: next_fetch, size: 2'd1, instr: 1'b1, default: '0},
              "incorrect or forbidden halfword request");
      if (out_valid) begin
        check(expected.size() != 0, "unexpected output or duplicate exception");
        want = expected[0];
        check(out_payload === want, $sformatf("IF/EX got %p, expected %p", out_payload, want));
        if (last_out) want = expected.pop_front();
      end

      if (req_valid && !req_ready) req_stalls++;
      if (rsp_valid && !rsp_ready) rsp_stalls++;
      if (out_valid && !out_ready) out_stalls++;
      if (last_rsp && (last_if || last_lsu)) turnovers++;
      if (last_req) begin
        accepts++;
        slot = ACCEPTED;
      end
      if (last_rsp) begin
        returns++;
        slot = EMPTY;
      end
      if (last_if || last_lsu) begin
        captures++;
        saved_req = last_lsu ? lsu_req : ifu_req;
        saved_lsu = last_lsu;
        slot = CAPTURED;
      end
      if (last_if) begin
        next_fetch += 32'd2;
        if_captures++;
      end
      check(captures - accepts == int'(slot == CAPTURED) &&
            accepts - returns == int'(slot == ACCEPTED), "request/response count mismatch");
    end
    clk = 1;
    #1;
    clk = 0;
  endtask

  task automatic begin_case(input string name);
    scenario = name;
    rst = 1;
    redirect_valid = 0;
    req_ready = 0;
    rsp_valid = 0;
    out_ready = 0;
    lsu_lock = 0;
    lsu_req_valid = 0;
    lsu_rsp_ready = 1;
    deny_en = 0;
    repeat (2) tick();
    rst = 0;
  endtask

  task automatic pass_case();
    cases_passed++;
    $display("PASS %s (capture=%0d accept=%0d response=%0d turnover=%0d stalls req/rsp/out=%0d/%0d/%0d)",
             scenario, captures, accepts, returns, turnovers, req_stalls, rsp_stalls, out_stalls);
  endtask

  task automatic expect_inst(input logic [31:0] pc, input logic [31:0] insn,
                             input logic [31:0] raw, input bit compressed);
    expected.push_back(if_ex_t'{pc: pc, inst: insn, raw_inst: raw, is_compressed: compressed,
                         inst_valid: 1'b1, exception: '0});
  endtask

  task automatic expect_fault(input logic [31:0] pc, input logic [3:0] cause,
                              input logic [31:0] tval, input logic [31:0] raw,
                              input bit compressed);
    expected.push_back(if_ex_t'{pc: pc, inst: '0, raw_inst: raw, is_compressed: compressed,
                         inst_valid: (cause == 4'd2), exception: '{valid: 1'b1, cause: cause, tval: tval}});
  endtask

  task automatic capture_fetch(input logic [31:0] addr);
    tick();
    check(last_if && saved_req.addr == addr, "expected fetch capture at specified address");
  endtask

  task automatic accept_external();
    req_ready = 1;
    tick();
    check(last_req && !last_if && !last_lsu && !last_rsp, "expected only external request acceptance");
    req_ready = 0;
  endtask

  task automatic respond(input logic [31:0] data, input bit error);
    rsp = '{rdata: data, error: error};
    rsp_valid = 1;
    tick();
    check(last_rsp, "expected response handshake");
    rsp_valid = 0;
  endtask

  task automatic redirect(input logic [31:0] addr);
    redirect_pc = addr;
    redirect_valid = 1;
    tick();
    redirect_valid = 0;
  endtask

  task automatic drain_fault();
    // Fault must stay queued and then stop fetching even once delivered.
    repeat (3) begin
      tick();
      check(out_valid && !pma_valid && !req_valid, "fault not held or fetch not stopped");
    end
    out_ready = 1;
    tick();
    check(last_out && expected.size() == 0, "fault did not drain exactly once");
    repeat (3) begin
      tick();
      check(!out_valid && !pma_valid && !req_valid, "fault retried before redirect");
    end
  endtask

  task automatic mixed_fifo_and_turnover();
    begin_case("mixed lengths, cross-word, FIFO full, LSU/IFU turnover");
    expect_inst(RESET_PC, 32'h00000013, 32'h0001, 1);
    expect_inst(RESET_PC + 2, 32'h01200113, 32'h01200113, 0);
    expect_inst(RESET_PC + 6, 32'h00100193, 32'h4185, 1);
    capture_fetch(RESET_PC);
    accept_external();
    respond(32'h0113_0001, 0);
    check(last_if && !sampled_out_valid, "first response did not turn over, or FIFO bypassed");
    accept_external();
    respond(32'h0113_0001, 0);
    check(last_if, "cross-word low half did not turn over with one FIFO slot in use");
    accept_external();

    // The old IFU response fills the FIFO under EXU backpressure. LSU can
    // take the slot immediately, without waiting for either IFU or EXU.
    lsu_req = '{addr: RAM_BASE + 32'h100, wdata: 32'h5a1234bc, wstrb: 4'b1100,
                size: 2'd1, write: 1'b1, instr: 1'b0};
    lsu_req_valid = 1;
    respond(32'h4185_0120, 0);
    check(last_lsu && !last_if, "LSU did not take slot while IFU FIFO filled");
    lsu_req_valid = 0;
    lsu_req = '1;
    repeat (8) tick();
    check(out_valid && !pma_valid, "full FIFO did not hold output and stop queries");
    accept_external();
    lsu_rsp_ready = 0;
    rsp_valid = 1;
    rsp = '{rdata: 32'h89abcdef, error: 1'b1};
    repeat (5) tick();
    check(!last_rsp && !last_if, "stalled LSU response released the slot");
    lsu_rsp_ready = 1;
    out_ready = 1;
    tick();
    check(last_rsp && last_if && last_out, "LSU-to-IFU turnover did not use the slot freed by pop");
    rsp_valid = 0;

    out_ready = 0;
    accept_external();
    out_ready = 1;
    // Check simultaneous FIFO push/pop and continued IFU requests. A memory
    // error is not generated here: low half 0120 must not be decoded twice.
    respond(32'h4185_0120, 0);
    check(last_if && last_out, "FIFO did not push/pop during continued fetch");
    tick();
    check(last_out && expected.size() == 0, "FIFO lost simultaneous push/pop result");
    pass_case();
  endtask

  task automatic fetch_fault(input bit second, input bit denied);
    logic [31:0] pc, bad_addr;
    begin_case($sformatf("%s on %s halfword", denied ? "PMA deny" : "memory error",
                         second ? "second" : "first"));
    if (denied && !second) redirect(UART_TX_ADDR); // actual platform fetch denial
    pc = (denied && !second) ? UART_TX_ADDR : RESET_PC;
    bad_addr = second ? pc + 32'd2 : pc;
    expect_fault(pc, 4'd1, bad_addr, 0, 0);
    deny_addr = bad_addr;
    deny_en = second && denied;
    if (second || !denied) begin
      capture_fetch(pc);
      accept_external();
      if (second) begin
        respond(32'hcafe_0113, 0);
        check(last_if != denied && !out_valid, "bad lookahead turned over or faulted on response edge");
        if (!denied) accept_external();
      end
      if (!denied) begin
        respond(32'hffff_ffff, 1);
        check(!last_if, "memory error continued fetching");
      end
    end
    if (denied) begin
      tick();
      check(!last_if && !last_req && !sampled_out_valid,
            "PMA denied address accessed or response bypassed FIFO");
    end
    drain_fault();
    check(if_captures == (denied ? (second ? 1 : 0) : (second ? 2 : 1)), "unexpected fault-path fetch count");
    redirect(RESET_PC + 32'h42);
    capture_fetch(RESET_PC + 32'h42);
    pass_case();
  endtask

  task automatic bad_prefix(input bit long_prefix);
    logic [15:0] bad_half;
    begin_case(long_prefix ? "unsupported long prefix" : "illegal compressed encoding");
    bad_half = long_prefix ? 16'hd51f : 16'h0000;
    expect_inst(RESET_PC, 32'h00000013, 32'h0001, 1);
    expect_fault(RESET_PC + 2, 4'd2, 0, {16'b0, bad_half}, !long_prefix);
    capture_fetch(RESET_PC);
    accept_external();
    respond({bad_half, 16'h0001}, 0);
    check(last_if, "second instruction did not enter arbiter");
    accept_external();
    respond({bad_half, 16'h0001}, 0);
    check(!last_if && if_captures == 2, "illegal prefix requested a successor");
    out_ready = 1;
    tick();
    check(last_out && expected.size() == 1, "older compressed instruction did not precede fault");
    out_ready = 0;
    drain_fault();
    pass_case();
  endtask

  task automatic lost_ifu_turnover();
    begin_case("LSU wins an eligible IFU continuation; IFU retries the same halfword");
    expect_inst(RESET_PC, 32'h01200113, 32'h01200113, 0);
    capture_fetch(RESET_PC);
    accept_external();
    lsu_req = '{addr: RAM_BASE + 32'h80, size: 2'd2, default: '0};
    lsu_req_valid = 1;
    rsp = '{rdata: 32'h0120_0113, error: 1'b0};
    rsp_valid = 1;
    #1;
    check(ifu_req_valid && !ifu_req_ready, "test did not present a competing IFU continuation");
    tick();
    check(last_rsp && last_lsu && !last_if && !sampled_out_valid,
          "LSU did not win while IFU accepted its low half");
    rsp_valid = 0;
    lsu_req_valid = 0;
    accept_external();
    respond(32'hf00dcafe, 0);
    check(last_if && saved_req.addr == RESET_PC + 2, "IFU skipped the unaccepted high half");
    accept_external();
    respond(32'h0120_0113, 0);
    out_ready = 1;
    tick();
    check(last_out && expected.size() == 0, "partial instruction did not survive losing the grant");
    pass_case();
  endtask

  task automatic redirect_and_drain();
    localparam logic [31:0] A = RESET_PC + 32'h12, B = RESET_PC + 32'h24,
                            C = RESET_PC + 32'h36, PRE = RESET_PC + 32'h40;
    begin_case("withdraw unaccepted request, drain registered request, newest A/B/C wins");
    lsu_lock = 1;
    repeat (3) tick();
    check(ifu_req_valid && !last_if && !req_valid, "IFU request not stalled before redirect");
    redirect(PRE);
    lsu_lock = 0;
    capture_fetch(PRE);
    redirect(A); // Old request is still registered, not yet accepted by memory.
    repeat (4) tick();
    accept_external();
    redirect(B);
    redirect(C);
    repeat (3) tick();
    respond(32'hdeadbeef, 1);
    check(!last_if && !last_out, "drain leaked a stale continuation or fault");
    expect_inst(C, 32'h00100193, 32'h4185, 1);
    capture_fetch(C);
    accept_external();
    respond(32'h4185_001f, 0); // Only high lane at C should be observed.
    out_ready = 1;
    tick();
    check(last_out && expected.size() == 0, "latest redirect target was not delivered");
    pass_case();
  endtask

  task automatic redirect_on_response();
    localparam logic [31:0] TARGET = RESET_PC + 32'h62;
    begin_case("redirect with old output, saved low half, error response and LSU turnover");
    expect_inst(RESET_PC, 32'h00000013, 32'h0001, 1);
    capture_fetch(RESET_PC);
    accept_external();
    respond(32'h0113_0001, 0);
    accept_external();
    respond(32'h0113_0001, 0);
    accept_external();
    lsu_req = '{addr: RAM_BASE + 32'h6c, size: 2'd2, default: '0};
    lsu_req_valid = 1;
    out_ready = 1;
    redirect_pc = TARGET;
    redirect_valid = 1;
    respond(32'hffff_ffff, 1);
    check(last_lsu && !last_if && !last_out, "same-edge redirect did not discard old work and grant LSU");
    lsu_req_valid = 0;
    redirect_valid = 0;
    expect_inst(TARGET, 32'h00000013, 32'h0001, 1);
    accept_external();
    respond(32'ha1b2c3d4, 0);
    check(last_if && saved_req.addr == TARGET, "redirect target did not take slot after LSU");
    accept_external();
    respond(32'h0001_001f, 0);
    tick();
    check(last_out && expected.size() == 0, "old low half or queued old instruction leaked into target");
    pass_case();
  endtask

  task automatic lock_window();
    begin_case("LSU fixed priority and lock over AMO-style read/write responses");
    lsu_req = '{addr: RAM_BASE + 32'h124, size: 2'd2, default: '0};
    lsu_req_valid = 1;
    // First prove priority with both valid and no lock.
    tick();
    check(ifu_req_valid && last_lsu && !last_if, "LSU did not win simultaneous unlocked requests");
    lsu_req_valid = 0;
    lsu_lock = 1;
    accept_external();
    respond(32'hfacefeed, 0);
    check(ifu_req_valid && !last_if, "lock allowed IFU to replace AMO read");
    repeat (3) tick();
    lsu_req.write = 1;
    lsu_req.wdata = 32'h12345678;
    lsu_req.wstrb = 4'hf;
    lsu_req_valid = 1;
    tick();
    check(last_lsu && !last_if, "lock blocked its own LSU write");
    lsu_req_valid = 0;
    accept_external();
    respond(32'h0, 0);
    check(!last_if, "lock released before final response edge");
    lsu_lock = 0;
    capture_fetch(RESET_PC);
    pass_case();
  endtask

  task automatic reset_in_flight();
    begin_case("shared reset wins over pending response, redirect and queued output");
    expect_inst(RESET_PC, 32'h00000013, 32'h0001, 1);
    capture_fetch(RESET_PC);
    accept_external();
    respond(32'h0113_0001, 0);
    accept_external();
    respond(32'h0113_0001, 0);
    accept_external();
    rst = 1;
    rsp_valid = 1;
    rsp = '1;
    redirect_valid = 1;
    redirect_pc = RESET_PC + 32'h52;
    lsu_req_valid = 1;
    req_ready = 1;
    out_ready = 1;
    repeat (2) tick();
    // The shared memory model also discards its pre-reset response.
    rsp_valid = 0;
    redirect_valid = 0;
    lsu_req_valid = 0;
    rst = 0;
    expect_inst(RESET_PC, 32'h00100193, 32'h4185, 1);
    capture_fetch(RESET_PC);
    accept_external();
    respond(32'h0000_4185, 0);
    tick();
    check(last_out && expected.size() == 0, "reset failed to restart cleanly at RESET_PC");
    pass_case();
  endtask

  // Explicit PRNG state makes +seed reproducible independently of simulator
  // random initialization. Build expectations from generated instructions,
  // not from returned DUT data or the DUT's decompressor.
  int unsigned rng;
  function automatic logic [31:0] random_word();
    rng ^= rng << 13;
    rng ^= rng >> 17;
    rng ^= rng << 5;
    return rng;
  endfunction

  task automatic random_stream(input int unsigned seed);
    localparam int INSTS = 192;
    logic [15:0] rom [2*INSTS];
    logic [31:0] pc, draw, word;
    int half_count, index;
    begin_case($sformatf("random mixed stream seed=%0d", seed));
    rng = seed == 0 ? 32'hfe12ab34 : seed;
    half_count = 0;
    for (int i = 0; i < INSTS; i++) begin
      pc = RESET_PC + 2*half_count;
      draw = random_word();
      case (draw[1:0])
        0: begin
          rom[half_count] = 16'h0001;
          half_count += 1;
          expect_inst(pc, 32'h00000013, 32'h0001, 1);
        end
        1: begin
          rom[half_count] = 16'h4185;
          half_count += 1;
          expect_inst(pc, 32'h00100193, 32'h4185, 1);
        end
        default: begin
          word = {draw[31:20], 5'd1, 3'd0, 5'd2, 7'h13};
          rom[half_count] = word[15:0];
          rom[half_count + 1] = word[31:16];
          half_count += 2;
          expect_inst(pc, word, word, 0);
        end
      endcase
    end
    deny_addr = RESET_PC + 2*half_count;
    deny_en = 1;
    expect_fault(deny_addr, 4'd1, deny_addr, 0, 0);

    for (int i = 0; i < 12000; i++) begin
      draw = random_word();
      req_ready = draw[1:0] == 0;
      out_ready = draw[4:2] < 3 || expected.size() <= 2;
      lsu_rsp_ready = draw[6:5] != 0;
      if (!lsu_req_valid && expected.size() != 0 && (slot == EMPTY || !saved_lsu) &&
          draw[10:7] < 3) begin
        lsu_req_valid = 1;
        lsu_req = '{addr: RAM_BASE + 32'h400 + {22'b0, draw[31:24], 2'b00},
                    size: 2'd2, wdata: draw, wstrb: draw[11] ? 4'hf : 4'h0,
                    write: draw[11], instr: 1'b0};
      end
      // Independently exercise lock gating; the directed AMO case checks its
      // exact phase boundaries. Fair, bounded-ready behavior is not assumed
      // to follow from the RTL; the loop fails explicitly on timeout.
      lsu_lock = draw[14:12] == 0;
      if (!rsp_valid && slot == ACCEPTED && draw[16:15] == 0) begin
        rsp_valid = 1;
        if (saved_lsu) begin
          rsp = '{rdata: saved_req.addr ^ saved_req.wdata, error: draw[17]};
        end else begin
          index = int'((saved_req.addr - RESET_PC) >> 1);
          check(index >= 0 && index < half_count, "fetch escaped generated program");
          index &= ~1;
          rsp = '{rdata: {(index+1 < half_count ? rom[index+1] : 16'hffff), rom[index]}, error: 1'b0};
        end
      end
      tick();
      if (last_rsp) rsp_valid = 0;
      if (last_lsu) lsu_req_valid = 0;
      if (expected.size() == 0 && slot == EMPTY && !lsu_req_valid) break;
    end
    check(expected.size() == 0 && slot == EMPTY && !lsu_req_valid, "random stream timed out");
    repeat (3) tick();
    check(if_captures == half_count && captures == accepts && accepts == returns,
          "random stream lost or duplicated a request/response");
    check(req_stalls != 0 && rsp_stalls != 0 && out_stalls != 0 && turnovers != 0,
          "random stream failed to exercise stalls or turnover");
    pass_case();
  endtask

  initial begin
    int unsigned seed;
    clk = 0;
    cycle = 0;
    cases_passed = 0;
    if (!$value$plusargs("seed=%d", seed)) seed = 1;
    mixed_fifo_and_turnover();
    fetch_fault(0, 1);
    fetch_fault(1, 1);
    fetch_fault(0, 0);
    fetch_fault(1, 0);
    bad_prefix(0);
    bad_prefix(1);
    lost_ifu_turnover();
    redirect_and_drain();
    redirect_on_response();
    lock_window();
    reset_in_flight();
    random_stream(seed);
    $display("Gate B PASS: %0d passed, 0 failed, 0 skipped; seed=%0d, cycles=%0d",
             cases_passed, seed, cycle);
    $finish;
  end
endmodule
