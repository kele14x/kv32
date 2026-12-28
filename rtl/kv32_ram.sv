// SPDX-License-Identifier: Apache-2.0
// Synthesizable unified RAM for the KV32 platform (spec 3.1, 4.x).
//
// - Single outstanding transaction, minimum one-clock response latency.
// - Byte-lane convention (spec 4.3): wdata is pre-shifted into lanes; reads
//   return the complete word and the core shifts/extracts (unrequested lanes
//   are don't-care for the core; the C++ bench model drives them as zero).
// - Synchronous active-high reset clears only the transaction state, never
//   the memory contents (spec 2.2). Reset together with kv32_platform; a
//   request accepted before reset is dropped and never answered afterwards.
// - INIT_FILE: $readmemh word image (one 32-bit hex word per line), installed
//   at elaboration (FPGA: M20K initialization; simulation: loader).
//
// Depth is WORDS = RAM_BYTES/4. For the default 128 KiB this maps to 64 M20K
// blocks on Agilex 5 (512x32 simple dual-port each); byte enables use the
// M20K byte-enable mode.

module kv32_ram #(
  parameter int unsigned WORDS = 32768,
  parameter INIT_FILE = ""
) (
  input  logic clk,
  input  logic rst,
  input  logic req_valid,
  output logic req_ready,
  input  kv32_pkg::mem_req_t req,
  output logic rsp_valid,
  input  logic rsp_ready,
  output kv32_pkg::mem_rsp_t rsp
);
  import kv32_pkg::*;

  // req.instr does not affect RAM access; the core selects the requested halfword lane.
  logic unused_instr;
  assign unused_instr = req.instr;

  localparam int unsigned ADDR_W = $clog2(WORDS);

  (* ramstyle = "M20K" *) logic [31:0] mem [0:WORDS-1];
  logic pending_q;
  logic [31:0] rdata_q;

  initial begin
    if (INIT_FILE != "") $readmemh(INIT_FILE, mem);
  end

  assign req_ready = !rst && !pending_q;
  assign rsp_valid = !rst && pending_q;
  // Writes present zero read data (spec 4.1); the mux is outside the M20K.
  assign rsp = '{rdata: write_q ? 32'b0 : rdata_q, error: 1'b0};

  logic write_q;
  logic [ADDR_W-1:0] word_addr;
  assign word_addr = req.addr[ADDR_W+1:2];

  // Byte-enable writes + registered read: inferable as simple dual-port M20K.
  // A read returns the complete word; the core extracts lanes (spec 4.3).
  always_ff @(posedge clk) begin
    if (req_valid && req_ready) begin
      if (req.write) begin
        if (req.wstrb[0]) mem[word_addr][7:0]   <= req.wdata[7:0];
        if (req.wstrb[1]) mem[word_addr][15:8]  <= req.wdata[15:8];
        if (req.wstrb[2]) mem[word_addr][23:16] <= req.wdata[23:16];
        if (req.wstrb[3]) mem[word_addr][31:24] <= req.wdata[31:24];
      end
      rdata_q <= mem[word_addr];
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      pending_q <= 1'b0;
      write_q <= 1'b0;
    end else if (req_valid && req_ready) begin
      pending_q <= 1'b1;
      write_q <= req.write;
    end else if (rsp_valid && rsp_ready) begin
      pending_q <= 1'b0;
    end
  end

`ifndef SYNTHESIS
  logic [1:0] lane;
  logic [3:0] lane_mask;
  assign lane = req.addr[1:0];
  assign lane_mask = ((4'h1 << (1 << req.size)) - 4'h1) << lane;
  always_ff @(posedge clk) begin
    if (!rst) begin
      assert (!req_valid || (req.size <= 2'd2
              && ((req.size == 2'd0) || ((req.size == 2'd1) && !req.addr[0])
                  || ((req.size == 2'd2) && (req.addr[1:0] == 2'b00)))))
        else $fatal(1, "kv32_ram: misaligned request");
      assert (!req_valid || req.wstrb == (req.write ? lane_mask : 4'h0))
        else $fatal(1, "kv32_ram: wstrb does not match size/lane");
      assert (!(req_valid && req_ready && rsp_valid && rsp_ready))
        else $fatal(1, "kv32_ram: same-edge request/response");
    end
  end
`endif
endmodule
