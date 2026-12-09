// SPDX-License-Identifier: Apache-2.0
// DE25-Nano (Terasic, Agilex 5 A5EB013BB23B) top level for KV32 M1.
//
// Clock: CLOCK1_50 (50 MHz board oscillator, PIN_V16).
// Reset: KEY[0] (active-low pushbutton) synchronized into the clock domain;
//        held asserted for >= 2 clocks after configuration (spec 2.2).
// UART:  TX only, routed to a 40-pin GPIO header pin (see kv32_de25.qsf;
//        connect a 3.3 V USB-UART adapter, 115200-ish baud at DIV=434).
// LEDs:  LEDR[0] heartbeat, LEDR[1] firmware "PASS" (tohost word == 1),
//        LEDR[2] any trap event observed. Active-low on this board.
//
// The whole KV32 platform resets together with the RAM wrapper (spec 2.2);
// no asynchronous input enters core control directly.

module kv32_de25_top (
  input  logic CLOCK1_50,
  input  logic [1:0] KEY,        // active-low
  output logic [7:0] LEDR,       // active-low
  output logic UART_TX           // to GPIO header (3.3 V)
);
  import kv32_pkg::*;

  // ---- Reset synchronization (board wrapper owns it, spec 2.2) ----
  logic [3:0] rst_pipe_q;
  logic rst;
  always_ff @(posedge CLOCK1_50) begin
    rst_pipe_q <= {rst_pipe_q[2:0], KEY[0]};   // KEY[0]=1 released
  end
  assign rst = !rst_pipe_q[3];                 // active-high, >= 4 clocks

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
    .WORDS(32768),                             // 128 KiB (default platform.json)
    .INIT_FILE("firmware.hex")
  ) ram (
    .clk(CLOCK1_50), .rst,
    .req_valid(ram_req_valid), .req_ready(ram_req_ready), .req(ram_req),
    .rsp_valid(ram_rsp_valid), .rsp_ready(ram_rsp_ready), .rsp(ram_rsp)
  );

  // ---- Status LEDs ----
  // The tohost word (RAM+0x1000) is observed on the RAM write port; the
  // firmware writes 1 on success. No extra bus master touches RAM (spec 3.1).
  logic pass_q, fail_q;
  logic [25:0] heartbeat_q;
  always_ff @(posedge CLOCK1_50) begin
    if (rst) begin
      pass_q <= 1'b0;
      fail_q <= 1'b0;
      heartbeat_q <= '0;
    end else begin
      heartbeat_q <= heartbeat_q + 26'd1;
      if (ram_req_valid && ram_req_ready && ram_req.write
          && ram_req.addr == 32'h80001000) begin
        pass_q <= (ram_req.wdata == 32'd1);
        fail_q <= (ram_req.wdata != 32'd1) && (ram_req.wdata != 32'd0);
      end
    end
  end
  assign LEDR[0] = !heartbeat_q[25];           // heartbeat
  assign LEDR[1] = !pass_q;                    // firmware PASS
  assign LEDR[2] = !fail_q;                    // firmware FAIL (nonzero code)
  assign LEDR[7:3] = 5'b11111;
endmodule
