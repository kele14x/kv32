// SPDX-License-Identifier: Apache-2.0
// Direct test of the synthesizable kv32_ram wrapper against a word-array model:
// byte/half/word lanes, backpressure, reset mid-transaction, init image.
module kv32_ram_tb;
  import kv32_pkg::*;
  localparam int unsigned WORDS = 1024;

  logic clk, rst;
  logic req_valid, req_ready, rsp_valid, rsp_ready;
  mem_req_t req;
  mem_rsp_t rsp;
  logic [31:0] model [0:WORDS-1];
  int unsigned errors = 0, checks = 0;

  kv32_ram #(.WORDS(WORDS)) dut (.*);

  always #5 clk <= ~clk;

  task automatic step();
    @(negedge clk);
    #1;
    @(posedge clk);
    #1;
  endtask

  task automatic transfer(input mem_req_t value, input int unsigned hold);
    logic [31:0] expected;
    logic [1:0] lane;
    logic [3:0] mask;
    lane = value.addr[1:0];
    mask = ((4'h1 << (1 << value.size)) - 4'h1) << lane;
    req = value;
    req_valid = 1;
    rsp_ready = 0;
    step();
    if (!rsp_valid) $fatal(1, "no response after acceptance");
    if (value.write) begin
      for (int b = 0; b < 4; b++)
        if (mask[b]) model[value.addr[11:2]][8*b +: 8] = value.wdata[8*b +: 8];
    end else begin
      expected = model[value.addr[11:2]];
      if (rsp.rdata !== expected) begin
        errors++;
        $display("read %08x: got %08x want %08x", value.addr, rsp.rdata, expected);
      end
      checks++;
    end
    if (rsp.error) $fatal(1, "unexpected error response");
    repeat (hold) step();
    if (!rsp_valid) $fatal(1, "response not held under backpressure");
    rsp_ready = 1;
    step();
    req_valid = 0;
    rsp_ready = 0;
    if (rsp_valid) $fatal(1, "response not consumed");
  endtask

  initial begin
    clk = 0;
    rst = 1;
    req_valid = 0;
    rsp_ready = 0;
    req = '0;
    for (int i = 0; i < WORDS; i++) model[i] = 32'h1000_0000 + i;
    // DUT has no init file here; write the model image through the port.
    repeat (2) step();
    rst = 0;
    for (int i = 0; i < WORDS; i++)
      transfer('{addr: 32'h8000_0000 + 4*i, wdata: model[i], wstrb: 4'hf,
                 size: 2'd2, write: 1'b1, instr: 1'b0}, 0);
    // Lane sweep: every size at every legal lane, plus hold cycles.
    for (int w = 0; w < 64; w++) begin
      for (int size = 0; size < 3; size++) begin
        for (int lane = 0; lane < 4; lane += (1 << size)) begin
          logic [31:0] addr;
          logic [3:0] mask;
          addr = 32'h8000_0000 + 4*w + lane;
          mask = ((4'h1 << (1 << size)) - 4'h1) << lane;
          transfer('{addr: addr, wdata: 32'hA5C3_96F0 << (8*lane), wstrb: mask,
                     size: 2'(size), write: 1'b1, instr: 1'b0}, w % 3);
          transfer('{addr: addr, wdata: '0, wstrb: 4'h0,
                     size: 2'(size), write: 1'b0, instr: 1'b0}, w % 2);
        end
      end
    end
    // Reset mid-transaction: accepted request must never be answered afterwards.
    req = '{addr: 32'h8000_0000, wdata: '0, wstrb: 4'h0, size: 2'd2, write: 1'b0, instr: 1'b0};
    req_valid = 1;
    step();
    if (!rsp_valid) $fatal(1, "expected pending response before reset");
    rst = 1;
    step();
    if (rsp_valid || req_ready) $fatal(1, "reset must clear transaction state");
    rst = 0;
    req_valid = 0;
    step();
    if (rsp_valid) $fatal(1, "stale response after reset");
    // Memory contents survive reset (spec 2.2).
    transfer('{addr: 32'h8000_0000, wdata: '0, wstrb: 4'h0, size: 2'd2, write: 1'b0, instr: 1'b0}, 0);
    if (errors != 0) $fatal(1, "%0d mismatches", errors);
    $display("kv32_ram_tb OK: %0d reads checked", checks);
    $finish;
  end

  initial begin
    #20_000_000;
    $fatal(1, "kv32_ram_tb timeout");
  end
endmodule
