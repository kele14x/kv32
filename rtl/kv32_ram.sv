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
  parameter int unsigned WORDS = kv32_pkg::RAM_BYTES / 4,
  parameter INIT_FILE = "",
  parameter logic [31:0] BASE = kv32_pkg::RAM_BASE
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
  localparam int unsigned ADDR_W = (WORDS > 1) ? $clog2(WORDS) : 1;
  localparam logic [34:0] LIMIT = {3'b0, BASE} + (35'(WORDS) << 2);

  if (WORDS == 0 || BASE[1:0] != 0 || LIMIT > 35'h1_0000_0000) begin : bad_configuration
    // An active unresolved instance makes an invalid configuration fail synthesis as well.
    kv32_ram_requires_aligned_nonempty_32bit_window invalid_configuration();
  end

  (* ramstyle = "M20K" *) logic [31:0] mem [0:WORDS-1];
  logic pending_q, write_q, error_q;
  logic req_fire, rsp_fire, commit_write, access_legal;
  logic [34:0] address_end;
  logic [3:0] lane_mask;
  logic [ADDR_W-1:0] word_addr, write_addr_q;
  logic [31:0] rdata_q, wdata_q;
  logic [3:0] wstrb_q;

  initial begin
    if (INIT_FILE != "") $readmemh(INIT_FILE, mem);
  end

  assign req_ready = !rst && !pending_q;
  assign rsp_valid = !rst && pending_q;
  assign req_fire = req_valid && req_ready;
  assign rsp_fire = rsp_valid && rsp_ready;
  // Writes and rejected requests return zero; the mux is outside the memory.
  assign rsp.rdata = write_q || error_q ? 32'b0 : rdata_q;
  assign rsp.error = error_q;
  assign address_end = {3'b0, req.addr} + (35'd1 << req.size);
  assign lane_mask = ((4'h1 << (1 << req.size)) - 4'h1) << req.addr[1:0];
  assign access_legal = req.addr >= BASE && address_end <= LIMIT && req.size <= 2'd2
                     && (req.size == 2'd0 || (req.size == 2'd1 && !req.addr[0])
                         || (req.size == 2'd2 && req.addr[1:0] == 2'b00))
                     && (!req.instr || (!req.write && req.size == 2'd1))
                     && req.wstrb == (req.write ? lane_mask : 4'h0);
  assign word_addr = ADDR_W'((req.addr - BASE) >> 2);
  assign commit_write = rsp_fire && write_q && !error_q;

  // Separate synchronous read and byte-enabled write ports; neither the array
  // nor the read register has a reset. A read snapshots the complete word.
  always_ff @(posedge clk) begin
    if (req_fire && access_legal && !req.write) rdata_q <= mem[word_addr];
    if (commit_write) begin
      for (int lane = 0; lane < 4; lane++) begin
        if (wstrb_q[lane]) mem[write_addr_q][8*lane +: 8] <= wdata_q[8*lane +: 8];
      end
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      pending_q <= 1'b0;
      write_q <= 1'b0;
      error_q <= 1'b0;
    end else if (req_fire) begin
      pending_q <= 1'b1;
      write_q <= req.write;
      error_q <= !access_legal;
      if (req.write && access_legal) begin
        write_addr_q <= word_addr;
        wdata_q <= req.wdata;
        wstrb_q <= req.wstrb;
      end
    end else if (rsp_fire) begin
      pending_q <= 1'b0;
    end
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    assert (!(req_fire && rsp_fire))
      else $fatal(1, "kv32_ram: same-edge request/response");
  end
`endif
endmodule
