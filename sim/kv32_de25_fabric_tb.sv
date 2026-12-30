// SPDX-License-Identifier: Apache-2.0
// This bench replaces only the core with an injectable initiator. The board,
// reset, fabric, MMIO, LED observer and local RAM are production RTL.
module kv32_core #(
  parameter bit TRACE_EN = 1'b1
) (
  input logic clk, rst, irq_msip, irq_mtip, irq_meip,
  output logic req_valid,
  input logic req_ready,
  output kv32_pkg::mem_req_t req,
  input logic rsp_valid,
  output logic rsp_ready,
  input kv32_pkg::mem_rsp_t rsp,
  output logic if_pma_valid, data_pma_valid,
  output kv32_pkg::pma_req_t if_pma, data_pma,
  input logic if_pma_allow, data_pma_allow,
  output logic event_valid,
  output kv32_pkg::trace_t trace
);
  assign if_pma_valid = 0;
  assign data_pma_valid = 0;
  assign if_pma = '0;
  assign data_pma = '0;
  assign event_valid = 0;
  assign trace = '0;
endmodule

module kv32_de25_fabric_tb;
  import kv32_pkg::*;
  localparam logic [31:0] TEST_TOHOST = RAM_BASE + 32'h1000;
  localparam logic [31:0] LAST = RAM_BASE + RAM_BYTES - 4;
  localparam logic [31:0] OUTSIDE = LAST + 4;
  localparam logic [31:0] SENTINEL = 32'h5eedcafe;
  localparam logic [31:0] DIRECT_BASE = RAM_BASE + 4;
  bit clk;
  logic [1:0] key = 2'b11;
  logic [7:0] leds;
  logic tx;
  kv32_de25_top board (.CLOCK1_50(clk), .KEY(key), .LEDR(leds), .UART_TX(tx));
  always #10 clk <= ~clk;

  logic direct_valid, direct_ready, direct_rsp_valid, direct_rsp_ready;
  mem_req_t direct_req;
  mem_rsp_t direct_rsp;
  kv32_ram #(.BASE(DIRECT_BASE), .WORDS(5)) direct (
    .clk, .rst(board.rst), .req_valid(direct_valid), .req_ready(direct_ready), .req(direct_req),
    .rsp_valid(direct_rsp_valid), .rsp_ready(direct_rsp_ready), .rsp(direct_rsp)
  );

  function automatic mem_req_t wr(input logic [31:0] addr, data);
    return '{addr: addr, wdata: data, wstrb: 4'hf, size: 2'd2, write: 1'b1, instr: 1'b0};
  endfunction

  function automatic mem_req_t rd(input logic [31:0] addr);
    return '{addr: addr, size: 2'd2, default: '0};
  endfunction

  task automatic tick;
    @(posedge clk);
    #1;
  endtask

  task automatic request(input mem_req_t value, input bit ram, mmio);
    board.platform.core.req = value;
    board.platform.core.req_valid = 1;
    board.platform.core.rsp_ready = 0;
    #1;
    if (!board.mon_req_ready || board.mon_rsp_valid || board.ram_req_valid != ram ||
        board.platform.mmio_req_valid != mmio)
      $fatal(1, "incorrect fabric request routing addr=%h size=%d strb=%b", value.addr, value.size, value.wstrb);
    tick();
    board.platform.core.req_valid = 0;
    // Change live address/strobes/data while response waits; the accepted
    // transaction, not this poison value, must drive both LED and RAM.
    board.platform.core.req = wr(TEST_TOHOST, 32'hdead);
    #1;
    if (board.mon_req_ready || !board.mon_rsp_valid) $fatal(1, "not single outstanding, or delayed response");
  endtask

  task automatic check_response(input bit error, input logic [31:0] data);
    if (!board.mon_rsp_valid || board.mon_rsp.error != error || board.mon_rsp.rdata !== data)
      $fatal(1, "missing/unstable response: got %p, expected error=%b data=%h", board.mon_rsp, error, data);
  endtask

  task automatic complete(input bit error, input logic [31:0] data, input bit write_ram);
    check_response(error, data);
    board.platform.core.rsp_ready = 1;
    #1;
    if (board.ram.commit_write != write_ram) $fatal(1, "incorrect RAM write-enable on response edge");
    tick();
    board.platform.core.rsp_ready = 0;
    if (board.mon_rsp_valid) $fatal(1, "fabric repeated a response");
  endtask

  task automatic rejected(input string label, input mem_req_t value);
    request(value, 0, 0);
    repeat (3) begin
      check_response(1, 0);
      if (board.ram.commit_write || board.platform.irq_msip || tx != 1)
        $fatal(1, "invalid transaction produced a side effect");
      tick();
    end
    complete(1, 0, 0);
    $display("PASS fabric rejected %s", label);
  endtask

  task automatic status_write(input mem_req_t value, input logic [1:0] prior, after_status,
                              input logic [31:0] before_data, after_data);
    request(value, 1, 0);
    repeat (3) begin
      check_response(0, 0);
      if (leds[2:1] != prior || board.ram.mem[1024] != before_data || board.ram.commit_write)
        $fatal(1, "LED or memory changed during response backpressure");
      tick();
    end
    complete(0, 0, 1);
    if (leds[2:1] != after_status || board.ram.mem[1024] != after_data)
      $fatal(1, "LED or memory did not reflect completed write");
    repeat (3) tick();
    if (leds[2:1] != after_status) $fatal(1, "LED status did not hold after completion");
  endtask

  task automatic cancel_status(input bit ready_on_reset);
    // Stage the button press. Accept the request one edge before the release
    // pipe drives reset. The request's earliest completion is under reset.
    @(negedge clk);
    key[0] = 0;
    tick();
    request(wr(TEST_TOHOST, 32'h99), 1, 0);
    check_response(0, 0);
    // One more edge remains free: hold ready low through it. At the next
    // would-be completion edge the common reset must dominate ready.
    tick();
    if (!board.rst || board.ram_rsp_valid || board.ram.commit_write)
      $fatal(1, "expected common reset before completion");
    board.platform.core.rsp_ready = ready_on_reset;
    repeat (2) tick();
    if (board.ram.mem[1024] != 1 || leds[2:1] != 2'b11 || board.mon_rsp_valid)
      $fatal(1, "reset failed to cancel pending tohost or preserve completed RAM");
    key[0] = 1;
    board.platform.core.rsp_ready = 0;
    wait (!board.rst);
    tick();
    if (board.mon_rsp_valid) $fatal(1, "stale response after button reset");
  endtask

  task automatic direct_transfer(input mem_req_t value, input bit error, input logic [31:0] data);
    direct_req = value;
    direct_valid = 1;
    #1;
    if (!direct_ready) $fatal(1, "direct RAM not ready");
    tick();
    direct_valid = 0;
    direct_req = wr(DIRECT_BASE, '1);
    repeat (3) begin
      if (!direct_rsp_valid || direct_rsp.error != error || direct_rsp.rdata !== data || direct.commit_write)
        $fatal(1, "incorrect/stale direct RAM response for %h", value.addr);
      tick();
    end
    direct_rsp_ready = 1;
    tick();
    direct_rsp_ready = 0;
  endtask

  initial begin
    mem_req_t bad;
    board.platform.core.req = '0;
    board.platform.core.req_valid = 0;
    board.platform.core.rsp_ready = 0;
    direct_valid = 0;
    direct_rsp_ready = 0;
    direct_req = '0;
    wait (!board.rst);
    tick();
    request(wr(RAM_BASE, SENTINEL), 1, 0);
    complete(0, 0, 1);
    request(wr(LAST, 32'h01234567), 1, 0);
    complete(0, 0, 1);
    rejected("first out-of-window aligned word (historic alias)", wr(OUTSIDE, 32'h55));
    rejected("misaligned BASE+1 word", wr(RAM_BASE + 1, 32'h55));
    rejected("full transfer crosses RAM end", wr(LAST + 1, 32'h55));
    bad = wr(RAM_BASE, 32'h55); bad.wstrb = 4'h1;
    rejected("bad write strobes", bad);
    bad = rd(RAM_BASE); bad.wstrb = 4'hf;
    rejected("bad read strobes", bad);
    bad = wr(RAM_BASE, 32'h55); bad.size = 2'd3;
    rejected("reserved width", bad);
    bad = rd(MSIP_ADDR); bad.instr = 1; bad.size = 2'd1;
    rejected("fetch from MMIO", bad);
    bad = wr(RAM_BASE, 32'h55); bad.instr = 1; bad.size = 2'd1; bad.wstrb = 4'h3;
    rejected("instruction write", bad);
    bad = wr(MSIP_ADDR, 1); bad.wstrb = 4'h1;
    rejected("malformed MMIO write", bad);
    rejected("read from UART TX", rd(UART_TX_ADDR));
    rejected("write to UART status", wr(UART_STATUS_ADDR, 1));
    request(rd(RAM_BASE), 1, 0);
    complete(0, SENTINEL, 0);
    request(rd(LAST), 1, 0);
    complete(0, 32'h01234567, 0);
    request(wr(MSIP_ADDR, 1), 0, 1);
    if (board.platform.irq_msip) $fatal(1, "early MSIP side effect");
    complete(0, 0, 0);
    if (!board.platform.irq_msip) $fatal(1, "valid MMIO write did not complete");
    request(wr(MSIP_ADDR, 0), 0, 1);
    complete(0, 0, 0);

    status_write(wr(TEST_TOHOST, 1), 2'b11, 2'b10, 0, 1);
    bad = wr(TEST_TOHOST, 2); bad.size = 2'd0; bad.wstrb = 4'h1;
    status_write(bad, 2'b10, 2'b10, 1, 2);
    status_write(wr(TEST_TOHOST, 7), 2'b10, 2'b01, 2, 7);
    status_write(wr(TEST_TOHOST, 0), 2'b01, 2'b11, 7, 0);
    // Inject a RAM-local rejection downstream of the valid fabric request.
    force board.ram.access_legal = 1'b0;
    request(wr(TEST_TOHOST, 9), 1, 0);
    release board.ram.access_legal;
    complete(1, 0, 0);
    if (leds[2:1] != 2'b11 || board.ram.mem[1024] != 0) $fatal(1, "error response changed status or RAM");
    status_write(wr(TEST_TOHOST, 1), 2'b11, 2'b10, 0, 1);
    cancel_status(0);
    status_write(wr(TEST_TOHOST, 1), 2'b11, 2'b10, 1, 1);
    cancel_status(1);
    $display("PASS response-aligned PASS/FAIL/clear, partial write, error, backpressure and both reset cases");

    direct_transfer(wr(DIRECT_BASE, SENTINEL), 0, 0);
    direct_transfer(wr(DIRECT_BASE + 16, 32'hbeef), 0, 0);
    direct_transfer(wr(DIRECT_BASE + 32, 32'h55), 1, 0); // would alias on truncated relative index
    direct_transfer(wr(DIRECT_BASE - 4, 32'h55), 1, 0);
    direct_transfer(wr(DIRECT_BASE + 17, 32'h55), 1, 0);
    direct_transfer(rd(DIRECT_BASE), 0, SENTINEL);
    direct_transfer(rd(DIRECT_BASE + 16), 0, 32'hbeef);
    $display("PASS direct RAM bypass: base-relative indexing, non-power-of-two depth, stable error, no alias");
    $finish;
  end

  initial begin #30000; $fatal(1, "fabric test watchdog"); end
endmodule
