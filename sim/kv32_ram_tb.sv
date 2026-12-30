// SPDX-License-Identifier: Apache-2.0
// Check RAM contents against a word-array model, including the write commit edge.
module kv32_ram_tb;
  import kv32_pkg::*;
  localparam int unsigned WORDS = 1024;
  localparam logic [31:0] BASE = 32'h8000_0000;
  localparam logic [31:0] POISON_ADDR = BASE + 4*(WORDS-1);

  logic clk, rst;
  logic req_valid, req_ready, rsp_valid, rsp_ready;
  mem_req_t req;
  mem_rsp_t rsp;
  logic [31:0] model [0:WORDS-1];
  int unsigned reads = 0, writes = 0, canceled = 0;
  int unsigned write_pulses;
  logic pending_write;

  kv32_ram #(.WORDS(WORDS)) dut (.*);

  always #5 clk <= ~clk;
  initial write_pulses = 0;
  always @(posedge clk) begin
    if (dut.commit_write !== (!rst && pending_write && rsp_valid && rsp_ready && !rsp.error))
      $fatal(1, "RAM write-enable was not exactly the successful write response handshake");
    if (dut.commit_write) write_pulses <= write_pulses + 1;
    if (rst || (rsp_valid && rsp_ready)) pending_write <= 0;
    else if (req_valid && req_ready) pending_write <= req.write;
  end

  task automatic step();
    @(posedge clk);
    #1;
  endtask

  function automatic mem_req_t read_word(input logic [31:0] addr);
    return '{addr: addr, size: 2'd2, default: '0};
  endfunction

  task automatic present(input mem_req_t value);
    req = value;
    req_valid = 1;
    rsp_ready = 0;
    #1;
    if (!req_ready || rsp_valid) $fatal(1, "RAM not idle before request");
    step();
    if (req_ready || !rsp_valid || rsp.error) $fatal(1, "no successful response after acceptance");
    req_valid = 0;
    // The request bus is no longer owned by this transaction. Change address,
    // enables and data to detect any use of live fields at the response edge.
    req = '{addr: POISON_ADDR, size: 2'd2, write: 1'b1, wstrb: 4'hf,
            wdata: ~value.wdata, instr: 1'b0};
  endtask

  task automatic transfer(input mem_req_t value, input int unsigned hold,
                          input bit initializing = 0);
    logic [31:0] expected;
    logic [9:0] word_index;
    int unsigned before_pulses;
    word_index = value.addr[11:2];
    before_pulses = write_pulses;
    expected = value.write ? '0 : model[word_index];
    present(value);
    for (int i = 0; i <= hold; i++) begin
      if (!rsp_valid || req_ready || rsp.error || rsp.rdata !== expected)
        $fatal(1, "bad/unstable RAM response at %08x: got %08x want %08x", value.addr, rsp.rdata, expected);
      if (value.write && !initializing && dut.mem[word_index] !== model[word_index])
        $fatal(1, "RAM changed before the write response at %08x", value.addr);
      if (i != int'(hold)) step();
    end
    if (write_pulses != before_pulses) $fatal(1, "write pulse before response handshake");
    rsp_ready = 1;
    step();
    if (rsp_valid || !req_ready) $fatal(1, "response not consumed");
    if (value.write) begin
      for (int b = 0; b < 4; b++) begin
        if (value.wstrb[b]) model[word_index][8*b +: 8] = value.wdata[8*b +: 8];
      end
      if (dut.mem[word_index] !== model[word_index] || write_pulses != before_pulses + 1)
        $fatal(1, "write did not commit exactly once with the saved lanes at %08x", value.addr);
      writes++;
    end else begin
      if (write_pulses != before_pulses) $fatal(1, "read caused a write pulse");
      reads++;
    end
    rsp_ready = 0;
  endtask

  task automatic reset_port();
    rst = 1;
    repeat (2) begin
      step();
      if (rsp_valid || req_ready) $fatal(1, "RAM handshake during reset");
    end
    rst = 0;
    rsp_ready = 0;
    step();
    if (rsp_valid || !req_ready) $fatal(1, "stale RAM response after reset");
  endtask

  task automatic cancel_write(input mem_req_t value, input bit ready_on_reset);
    logic [9:0] word_index;
    int unsigned before_pulses;
    word_index = value.addr[11:2];
    before_pulses = write_pulses;
    present(value);
    repeat (3) begin
      if (dut.mem[word_index] !== model[word_index] || !rsp_valid || rsp.rdata !== '0)
        $fatal(1, "RAM changed while a write waited for its response");
      step();
    end
    if (ready_on_reset) begin
      // A successful response would have been consumed at the next edge.
      rsp_ready = 1;
      #1;
      if (!rsp_valid) $fatal(1, "no pending write to cancel on its would-be completion edge");
    end
    reset_port();
    if (write_pulses != before_pulses) $fatal(1, "reset committed a pending write");
    transfer(read_word({value.addr[31:2], 2'b00}), 1);
    canceled++;
  endtask

  initial begin
    clk = 0;
    rst = 1;
    req_valid = 0;
    rsp_ready = 0;
    req = '0;
    // DUT has no init file here; write a known image through the port.
    repeat (2) step();
    rst = 0;
    for (int i = 0; i < WORDS; i++) begin
      transfer(mem_req_t'{addr: BASE + 4*i, wdata: 32'h1000_0000 + i, wstrb: 4'hf,
                 size: 2'd2, write: 1'b1, instr: 1'b0}, 0, 1);
    end

    // Lane sweep: every size at every legal lane, plus response stalls.
    for (int w = 0; w < 64; w++) begin
      for (int size = 0; size < 3; size++) begin
        for (int lane = 0; lane < 4; lane += (1 << size)) begin
          logic [31:0] addr;
          logic [3:0] mask;
          addr = BASE + 4*w + lane;
          mask = ((4'h1 << (1 << size)) - 4'h1) << lane;
          transfer(mem_req_t'{addr: addr, wdata: 32'hA5C3_96F0 << (8*lane), wstrb: mask,
                     size: 2'(size), write: 1'b1, instr: 1'b0}, w % 3);
          transfer(mem_req_t'{addr: addr, size: 2'(size), default: '0}, w % 2);
        end
      end
    end

    // Retain the mid-read reset regression, then exercise both write reset
    // boundaries for byte, upper halfword and word. The whole-word readback
    // checks that unselected lanes survive a committed partial write.
    present(read_word(BASE));
    reset_port();
    transfer(read_word(BASE), 0);
    for (int size = 0; size < 3; size++) begin
      logic [31:0] addr;
      logic [1:0] lane;
      mem_req_t value;
      addr = BASE + 32'h100 + 4*size;
      lane = (size == 0) ? 2'd1 : ((size == 1) ? 2'd2 : 2'd0);
      value = '{addr: addr + 32'(lane), wdata: 32'hBADC_37E9 << (8*lane),
                wstrb: ((4'h1 << (1 << size)) - 4'h1) << lane,
                size: 2'(size), write: 1'b1, instr: 1'b0};
      cancel_write(value, 0);
      cancel_write(value, 1);
      transfer(value, 4);
      reset_port();
      transfer(read_word(addr), 0);
    end
    // Confirm the poisoned request bus never redirected a pending write here.
    transfer(read_word(POISON_ADDR), 0);
    if (writes != write_pulses) $fatal(1, "RAM write pulse count disagrees with successful writes");
    $display("kv32_ram_tb OK: %0d reads, %0d write commits, %0d reset-canceled writes",
             reads, writes, canceled);
    $finish;
  end

  initial begin
    #20_000_000;
    $fatal(1, "kv32_ram_tb timeout");
  end
endmodule
