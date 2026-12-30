// SPDX-License-Identifier: Apache-2.0
// DE25-Nano (Terasic, Agilex 5 A5EB013BB23BE4SR1) top level for KV32 M2.
// CLOCK1_50 (PIN_V16, 3.3-V LVCMOS) is the 50 MHz clock; KEY[0] (PIN_C8,
// 3.3-V LVCMOS, active-low) can assert reset, and the Agilex 5 Reset Release IP
// holds reset until the fabric enters user mode.
// Logical LEDs (active-low): [0] heartbeat, [1] firmware PASS, [2] firmware FAIL.
// UART_TX (PIN_H16 = GPIO_0[0]/JP1 pin 1, 3.3-V LVCMOS) is TX-only.

module kv32_de25_top #(
  parameter int unsigned RAM_WORDS = kv32_pkg::RAM_BYTES / 4
) (
  input  logic CLOCK1_50,
  input  logic [1:0] KEY,        // active-low
  output logic [7:0] LEDR,       // active-low
  output logic UART_TX
);
  import kv32_pkg::*;
  // Fixed firmware ABI; preparation also checks test_tohost == ram_base + 0x1000.
  localparam logic [31:0] BOARD_TOHOST = RAM_BASE + 32'h1000;

  // Fail elaboration (including synthesis) if the preparation script was
  // bypassed with an unsupported address layout or a mismatched RAM depth.
  if (RAM_BASE != 32'h8000_0000 || RAM_BYTES != 32'h0002_0000 ||
      RESET_PC != RAM_BASE || MTVEC_RESET != RAM_BASE + 32'h100 ||
      RAM_WORDS != RAM_BYTES / 4) begin : bad_configuration
    kv32_de25_requires_default_128KiB_layout_and_matching_RAM_WORDS invalid_configuration();
  end

  // Agilex 5 Reset Release IP holds user logic in reset until the full fabric
  // enters user mode. Generic simulation/synthesis uses ninit_done = 0; the
  // Quartus flow instantiates the reset release endpoint (QUARTUS_SYNTH).
  logic ninit_done;
`ifdef QUARTUS_SYNTH
  altera_s10_user_rst_clkgate reset_release (.ninit_done(ninit_done));
`else
  assign ninit_done = 1'b0;
`endif

  // FPGA configuration must initialize these registers to zero. With a
  // valid clock, release takes two synchronization clocks and four hold
  // clocks even when the button starts released. Any sampled button press
  // or ninit_done high reloads the hold chain; reset delivered to platform
  // and RAM is synchronous.
  logic [1:0] key_sync_q = '0;
  logic [3:0] release_q = '0;
  logic rst;
  always_ff @(posedge CLOCK1_50) begin
    key_sync_q <= {key_sync_q[0], KEY[0] & ~ninit_done};
    release_q <= key_sync_q[1] ? {release_q[2:0], 1'b1} : '0;
  end
  assign rst = !release_q[3];

  // ---- Platform + RAM ----
  logic ram_req_valid, ram_req_ready, ram_rsp_valid, ram_rsp_ready;
  mem_req_t ram_req;
  mem_rsp_t ram_rsp;
  logic event_valid;
  trace_t trace;
  // Monitor port is observation-only; Quartus/yosys require real nets on
  // outputs, so dangling wires are declared and intentionally unused.
  logic mon_req_valid, mon_req_ready, mon_rsp_valid, mon_rsp_ready;
  mem_req_t mon_req;
  mem_rsp_t mon_rsp;
  logic unused_mon;
  assign unused_mon = mon_req_valid ^ mon_req_ready ^ mon_rsp_valid ^ mon_rsp_ready
                    ^ (^mon_req.addr) ^ (^mon_rsp.rdata);

  kv32_platform #(.TRACE_EN(1'b0)) platform (
    .clk(CLOCK1_50), .rst, .irq_meip(1'b0),
    .ram_req_valid, .ram_req_ready, .ram_req,
    .ram_rsp_valid, .ram_rsp_ready, .ram_rsp,
    .mon_req_valid, .mon_req_ready, .mon_req,
    .mon_rsp_valid, .mon_rsp_ready, .mon_rsp,
    .uart_tx(UART_TX),
    .event_valid, .trace
  );

  kv32_ram #(
    .BASE(RAM_BASE), .WORDS(RAM_WORDS),
    .INIT_FILE("firmware.hex")
  ) ram (
    .clk(CLOCK1_50), .rst,
    .req_valid(ram_req_valid), .req_ready(ram_req_ready), .req(ram_req),
    .rsp_valid(ram_rsp_valid), .rsp_ready(ram_rsp_ready), .rsp(ram_rsp)
  );

  // ---- Status LEDs ----
  // Latch address/size/enable qualification and data from the accepted RAM
  // request, but change status only when its successful response commits.
  logic pass_q, fail_q, tohost_write_q;
  logic [31:0] tohost_data_q;
  logic [25:0] heartbeat_q;
  always_ff @(posedge CLOCK1_50) begin
    if (rst) begin
      pass_q <= 1'b0;
      fail_q <= 1'b0;
      tohost_write_q <= 1'b0;
      tohost_data_q <= '0;
      heartbeat_q <= '0;
    end else begin
      heartbeat_q <= heartbeat_q + 26'd1;
      if (ram_req_valid && ram_req_ready) begin
        tohost_write_q <= ram_req.write && !ram_req.instr && ram_req.addr == BOARD_TOHOST
                          && ram_req.size == 2'd2 && ram_req.wstrb == 4'hf;
        tohost_data_q <= ram_req.wdata;
      end else if (ram_rsp_valid && ram_rsp_ready) begin
        if (tohost_write_q && !ram_rsp.error) begin
          pass_q <= tohost_data_q == 32'd1;
          fail_q <= tohost_data_q != 32'd1 && tohost_data_q != 32'd0;
        end
        tohost_write_q <= 1'b0;
      end
    end
  end
  assign LEDR[0] = !heartbeat_q[25];           // heartbeat
  assign LEDR[1] = !pass_q;                    // firmware PASS
  assign LEDR[2] = !fail_q;                    // firmware FAIL (nonzero code)
  assign LEDR[7:3] = 5'b11111;
endmodule
