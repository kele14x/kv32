// Standalone verification of the Commit, PMA and Arbiter boundaries of the LSU.
module kv32_lsu_tb;
  import kv32_pkg::*;
  localparam logic [31:0] A = RAM_BASE + 32'h200, B = A + 4;
  localparam logic [31:0] WORD = 32'h834c_a572, SRC = 32'ha1b2_c3d4;

  logic clk, rst, reservation_clear;
  logic cmd_valid, cmd_ready, result_valid, result_ready;
  lsu_desc_t cmd_payload;
  lsu_result_t result_payload;
  logic pma_valid, pma_allow;
  pma_req_t pma;
  logic req_valid, req_ready, rsp_valid, rsp_ready, atomic_lock;
  mem_req_t req;
  mem_rsp_t rsp;
  int unsigned commands, requests, responses, results;
  int unsigned canceled_commands = 0, canceled_requests = 0;

  kv32_lsu dut (.*);
  always #5 clk <= ~clk;
  initial begin
    commands = 0;
    requests = 0;
    responses = 0;
    results = 0;
  end
  always @(posedge clk) begin
    if (cmd_valid && cmd_ready) commands <= commands + 1;
    if (req_valid && req_ready) requests <= requests + 1;
    if (rsp_valid && rsp_ready) responses <= responses + 1;
    if (result_valid && result_ready) results <= results + 1;
  end

  task automatic tick();
    @(posedge clk);
    #1;
  endtask

  function automatic lsu_desc_t op(input pma_kind_t kind, input logic [31:0] addr = A,
                                   input logic [1:0] size = 2'd2,
                                   input logic [31:0] store_data = SRC);
    return '{kind: kind, addr: addr, size: size, store_data: store_data,
             amo_op: AMO_SWAP, default: '0};
  endfunction

  function automatic mem_req_t read_req(input logic [31:0] addr, input logic [1:0] size = 2'd2);
    return '{addr: addr, size: size, default: '0};
  endfunction

  function automatic mem_req_t write_req(input logic [31:0] addr, input logic [1:0] size,
                                          input logic [3:0] mask, input logic [31:0] wdata);
    return '{addr: addr, size: size, write: 1'b1, wstrb: mask, wdata: wdata, instr: 1'b0};
  endfunction

  function automatic lsu_result_t value(input logic [31:0] data = 0,
                                        input logic [3:0] rmask = 0, wmask = 0,
                                        input logic [31:0] rdata = 0, wdata = 0);
    return '{data: data, exception: '0,
             mem: '{rmask: rmask, wmask: wmask, rdata: rdata, wdata: wdata}};
  endfunction

  function automatic lsu_result_t fault(input logic [3:0] cause, input logic [31:0] addr);
    return '{exception: '{valid: 1'b1, cause: cause, tval: addr}, default: '0};
  endfunction

  task automatic idle();
    if (!cmd_ready || pma_valid || req_valid || rsp_ready || result_valid || atomic_lock)
      $fatal(1, "LSU not idle or repeated a completed command");
  endtask

  task automatic launch(input lsu_desc_t d, input bit aligned = 1, permit = 1);
    idle();
    pma_allow = permit;
    cmd_payload = d;
    cmd_valid = 1;
    tick();
    cmd_valid = 0;
    cmd_payload = op(PMA_STORE, B + 32'h80, 2'd0, ~d.store_data);
    if (cmd_ready || req_valid || rsp_ready || atomic_lock || pma_valid !== aligned)
      $fatal(1, "LSU CHECK not isolated or misaligned access presented to PMA: %p", d);
    if (aligned && pma !== pma_req_t'{addr: d.addr, size: d.size, kind: d.kind})
      $fatal(1, "PMA query did not describe the original transfer: %p", pma);
  endtask

  task automatic preflight(input lsu_desc_t d);
    launch(d);
    if (result_valid) $fatal(1, "unexpected local completion for %p", d);
    tick();
    pma_allow = 0; // Once checked, request issuance must not depend on live PMA/command.
  endtask

  task automatic check_result(input lsu_result_t expected);
    if (!result_valid || result_payload !== expected)
      $fatal(1, "wrong/missing result: got valid=%b %p want %p", result_valid, result_payload, expected);
  endtask

  task automatic local_done(input lsu_desc_t d, input bit aligned, permit,
                            input lsu_result_t expected);
    int unsigned req_before;
    req_before = requests;
    req_ready = 1;
    launch(d, aligned, permit);
    check_result(expected);
    tick();
    idle();
    if (requests != req_before) $fatal(1, "local completion issued a bus request");
    req_ready = 0;
  endtask

  task automatic check_request(input mem_req_t expected, input bit locked);
    if (!req_valid || cmd_ready || rsp_ready || result_valid || pma_valid || req !== expected ||
        atomic_lock !== locked)
      $fatal(1, "wrong/stalled request: got valid=%b lock=%b %p want lock=%b %p",
             req_valid, atomic_lock, req, locked, expected);
  endtask

  task automatic accept_request(input mem_req_t expected, input int unsigned stall,
                                input bit locked = 0);
    req_ready = 0;
    repeat (stall) begin
      check_request(expected, locked);
      tick();
    end
    check_request(expected, locked);
    req_ready = 1;
    tick();
    req_ready = 0;
    if (!rsp_ready || req_valid || result_valid || atomic_lock !== locked)
      $fatal(1, "LSU did not reserve the response slot immediately after request acceptance");
  endtask

  task automatic respond(input mem_rsp_t incoming, input lsu_result_t expected,
                         input int unsigned stall, input bit locked = 0, terminal = 1);
    for (int i = 0; i < stall; i++) begin
      req_ready = 1'(i);  // No dependence on next request grant in the wait state.
      #1;
      if (!rsp_ready || cmd_ready || req_valid || result_valid || pma_valid || atomic_lock !== locked)
        $fatal(1, "response wait is not independent of the next request grant");
      tick();
    end
    req_ready = 0;
    rsp = incoming;
    rsp_valid = 1;
    #1;
    if (!rsp_ready || req_valid || cmd_ready || atomic_lock !== locked)
      $fatal(1, "LSU did not accept the response independently or released the AMO lock early");
    if (terminal) check_result(expected);
    else if (result_valid) $fatal(1, "AMO read retired before its write");
    tick();
    rsp_valid = 0;
    rsp = '{rdata: ~incoming.rdata, error: 1'b0}; // Poison the AMO read data after acceptance.
    if (terminal) idle();
  endtask

  task automatic load_case(input lsu_desc_t d, input logic [31:0] word_data, reg_data,
                           input logic [3:0] mask, input logic [31:0] lane_data);
    preflight(d);
    accept_request(read_req(d.addr, d.size), 3);
    respond(mem_rsp_t'{rdata: word_data, error: 1'b0}, value(reg_data, mask, 0, lane_data), 5);
  endtask

  task automatic store_case(input lsu_desc_t d, input logic [3:0] mask,
                            input logic [31:0] shifted, input int unsigned stall = 3);
    preflight(d);
    accept_request(write_req(d.addr, d.size, mask, shifted), stall);
    respond('0, value(0, 0, mask, 0, shifted & {{8{mask[3]}}, {8{mask[2]}}, {8{mask[1]}}, {8{mask[0]}}}), stall);
  endtask

  task automatic lr(input logic [31:0] addr = A);
    load_case(op(PMA_LR, addr), WORD, WORD, 4'hf, WORD);
  endtask

  task automatic sc_fail(input logic [31:0] addr = A);
    local_done(op(PMA_SC, addr), 1, 1, value(1));
  endtask

  task automatic clear_reservation();
    idle();
    reservation_clear = 1;
    tick();
    reservation_clear = 0;
  endtask

  task automatic bus_fault(input lsu_desc_t d, input logic [3:0] cause);
    bit wr;
    wr = d.kind == PMA_STORE || d.kind == PMA_SC;
    preflight(d);
    accept_request(wr ? write_req(d.addr, d.size, 4'hf, d.store_data) : read_req(d.addr, d.size), 6, d.kind == PMA_AMO);
    respond(mem_rsp_t'{rdata: 32'hffff_ffff, error: 1'b1}, fault(cause, d.addr), 7, d.kind == PMA_AMO);
  endtask

  task automatic amo_case(input amo_op_t funct, input logic [31:0] old_data, operand, new_data,
                          input logic [1:0] ordering, input logic [31:0] addr = A,
                          input bit write_error = 0);
    lsu_desc_t d;
    d = op(PMA_AMO, addr, 2'd2, operand);
    d.amo_op = funct;
    {d.aq, d.rl} = ordering;
    preflight(d);
    accept_request(read_req(d.addr, d.size), 4, 1);
    respond(mem_rsp_t'{rdata: old_data, error: 1'b0}, '0, 8, 1, 0);
    // No unlock on the AMO read turnover edge or while the write request stalls.
    accept_request(write_req(d.addr, d.size, 4'hf, new_data), 9, 1);
    respond(mem_rsp_t'{rdata: 32'haaaa_aaaa, error: write_error},
            write_error ? fault(4'd7, addr) : value(old_data, 4'hf, 4'hf, old_data, new_data), 6, 1);
  endtask

  task automatic reset_lsu();
    // Potential command, request and result receivers/senders active during reset.
    rst = 1;
    cmd_valid = 1;
    req_ready = 1;
    result_ready = 0;
    repeat (2) begin
      #1;
      if (cmd_ready || pma_valid || req_valid || rsp_ready || result_valid || atomic_lock)
        $fatal(1, "LSU handshake/PMA/lock during reset");
      tick();
    end
    rst = 0;
    result_ready = 1;
    cmd_valid = 0;
    req_ready = 0;
    rsp_valid = 0; // The shared fabric drops any pre-reset response too.
    tick();
    idle();
  endtask

  initial begin
    logic [31:0] word_data, unsigned_data, signed_data, lane_data;
    logic [3:0] mask;
    lsu_desc_t d;

    clk = 0;
    rst = 1;
    reservation_clear = 0;
    rsp_valid = 0;
    pma_allow = 0;
    reset_lsu();

    // Sweep all legal lanes with nonzero garbage outside the active read lanes.
    // Both signs on each byte and halfword, and full (not strobe-masked) shifted writes.
    for (int size = 0; size < 3; size++) begin
      for (int lane = 0; lane < 4; lane += (1 << size)) begin
        mask = 4'(((1 << (1 << size)) - 1) << lane);
        for (int polarity = 0; polarity < 2; polarity++) begin
          word_data = polarity == 0 ? WORD : ~WORD;
          case (size)
            0: begin
              unsigned_data = 32'(word_data[8*lane +: 8]);
              signed_data = 32'($signed(word_data[8*lane +: 8]));
            end
            1: begin
              unsigned_data = 32'(word_data[8*lane +: 16]);
              signed_data = 32'($signed(word_data[8*lane +: 16]));
            end
            default: begin
              unsigned_data = word_data;
              signed_data = word_data;
            end
          endcase
          lane_data = unsigned_data << (8*lane);
          d = op(PMA_LOAD, A + lane, 2'(size));
          load_case(d, word_data, signed_data, mask, lane_data);
          if (size != 2) begin
            d.is_unsigned = 1;
            load_case(d, word_data, unsigned_data, mask, lane_data);
          end
        end
        store_case(op(PMA_STORE, A + lane, 2'(size)), mask, SRC << (8*lane));
      end
    end
    $display("LSU lanes: all legal BE/HE/word lanes, extensions and shifted write trace");

    // Alignment has priority whether or not the PMA would permit the command.
    local_done(op(PMA_LOAD, A+1, 2'd1), 0, 0, fault(4'd4, A+1));
    local_done(op(PMA_STORE, A+2), 0, 1, fault(4'd6, A+2));
    local_done(op(PMA_LR, A+2), 0, 0, fault(4'd4, A+2));
    local_done(op(PMA_SC, A+1), 0, 0, fault(4'd6, A+1));
    local_done(op(PMA_AMO, A+2), 0, 0, fault(4'd6, A+2));
    local_done(op(PMA_LOAD, 32'hffff_fffe, 2'd1), 1, 0, fault(4'd5, 32'hffff_fffe));
    local_done(op(PMA_STORE, UART_STATUS_ADDR), 1, 0, fault(4'd7, UART_STATUS_ADDR));
    local_done(op(PMA_LR, MSIP_ADDR), 1, 0, fault(4'd5, MSIP_ADDR));
    local_done(op(PMA_SC, MSIP_ADDR), 1, 0, fault(4'd7, MSIP_ADDR));
    local_done(op(PMA_AMO, MSIP_ADDR), 1, 0, fault(4'd7, MSIP_ADDR));
    bus_fault(op(PMA_LOAD), 4'd5);
    bus_fault(op(PMA_STORE), 4'd7);
    bus_fault(op(PMA_LR), 4'd5);
    sc_fail(); // A failed LR cannot establish a reservation.
    $display("LSU faults: aligned-first PMA, atomic MMIO denial, and precise initial response errors");

    lr();
    load_case(op(PMA_LOAD, B), WORD, WORD, 4'hf, WORD);
    store_case(op(PMA_STORE, B), 4'hf, SRC);
    repeat (10) tick();
    store_case(op(PMA_SC), 4'hf, SRC, 32); // Match consumed once, long request and response stalls.
    sc_fail();
    lr();
    sc_fail(B);
    sc_fail(); // The mismatch to B consumed A.
    lr();
    lr(B);
    store_case(op(PMA_SC, B), 4'hf, SRC);
    sc_fail(A);
    lr();
    bus_fault(op(PMA_SC), 4'd7);
    sc_fail(); // An accepted SC consumed its match even if its bus write failed.
    lr();
    local_done(op(PMA_SC), 1, 0, fault(4'd7, A));
    store_case(op(PMA_SC), 4'hf, SRC); // Local fault does not consume before trap entry.
    lr();
    clear_reservation(); // Commit drives this on trap entry or MRET retirement.
    sc_fail();
    for (int size = 0; size < 3; size++) begin
      int lane;
      lane = size == 2 ? 0 : 2;
      lr();
      // Same value still invalidates the reservation, including upper lanes.
      store_case(op(PMA_STORE, A + lane, 2'(size), WORD >> (8*lane)),
                 4'(((1 << (1 << size)) - 1) << lane), WORD & (32'hffff_ffff << (8*lane)));
      sc_fail();
    end
    $display("LSU LR/SC: replacement, one consume, overlap, nonoverlap, clear and stalled matching SC");

    for (int order_bits = 0; order_bits < 4; order_bits++) begin
      amo_case(AMO_SWAP, WORD, SRC, SRC, 2'(order_bits));
      amo_case(AMO_ADD, 32'hffff_fffe, 32'd3, 32'd1, 2'(order_bits));
      amo_case(AMO_XOR, 32'h5a5a_00ff, 32'hffff_0f0f, 32'ha5a5_0ff0, 2'(order_bits));
      amo_case(AMO_AND, 32'h5a5a_00ff, 32'hffff_0f0f, 32'h5a5a_000f, 2'(order_bits));
      amo_case(AMO_OR, 32'h5a5a_00ff, 32'hffff_0f0f, 32'hffff_0fff, 2'(order_bits));
      amo_case(AMO_MIN, 32'h8000_0000, 32'd1, 32'h8000_0000, 2'(order_bits));
      amo_case(AMO_MAX, 32'd1, 32'h8000_0000, 32'd1, 2'(order_bits));
      amo_case(AMO_MINU, 32'h8000_0000, 32'd1, 32'd1, 2'(order_bits));
      amo_case(AMO_MAXU, 32'd1, 32'h8000_0000, 32'h8000_0000, 2'(order_bits));
    end
    lr();
    amo_case(AMO_SWAP, WORD, WORD, WORD, 0, B);
    store_case(op(PMA_SC), 4'hf, SRC);
    lr();
    amo_case(AMO_SWAP, WORD, WORD, WORD, 0);
    sc_fail();
    lr();
    bus_fault(op(PMA_AMO), 4'd7);
    amo_case(AMO_SWAP, WORD, SRC, SRC, 0, A, 1);
    store_case(op(PMA_SC), 4'hf, SRC); // Neither AMO error is a successful overlapping write.
    $display("LSU AMOs: all nine functions, four aq/rl forms, both error phases, lock through completion");

    // Reset during preflight, stalled SC request, ordinary response, and both
    // AMO write states. The last reset cancels a would-be final write result.
    launch(op(PMA_LOAD));
    canceled_commands++;
    reset_lsu();
    lr();
    preflight(op(PMA_SC));
    check_request(write_req(A, 2'd2, 4'hf, SRC), 0);
    canceled_commands++;
    reset_lsu();
    sc_fail();
    lr();
    preflight(op(PMA_LOAD));
    accept_request(read_req(A), 0);
    canceled_commands++;
    canceled_requests++;
    reset_lsu();
    sc_fail(); // Reset clears a reservation even if the canceled command did not touch it.
    for (int phase = 0; phase < 3; phase++) begin
      lr();
      preflight(op(PMA_AMO));
      accept_request(read_req(A), 0, 1);
      if (phase == 0) canceled_requests++; // Waiting for the AMO read response.
      else begin
        respond(mem_rsp_t'{rdata: WORD, error: 1'b0}, '0, 0, 1, 0);
        if (phase == 1) check_request(write_req(A, 2'd2, 4'hf, SRC), 1);
        else begin
          accept_request(write_req(A, 2'd2, 4'hf, SRC), 0, 1);
          rsp = '0;
          rsp_valid = 1;
          #1;
          check_result(value(WORD, 4'hf, 4'hf, WORD, SRC));
          canceled_requests++;
        end
      end
      canceled_commands++;
      reset_lsu();
      sc_fail();
    end
    load_case(op(PMA_LOAD), WORD, WORD, 4'hf, WORD);
    if (commands != results + canceled_commands || requests != responses + canceled_requests)
      $fatal(1, "command/request conservation failed: cmd=%0d results=%0d req=%0d rsp=%0d",
             commands, results, requests, responses);
    $display("kv32_lsu_tb OK: %0d results, %0d responses, %0d canceled commands, %0d canceled requests",
             results, responses, canceled_commands, canceled_requests);
    $finish;
  end

  initial begin
    #100_000;
    $fatal(1, "kv32_lsu_tb timeout");
  end
endmodule
