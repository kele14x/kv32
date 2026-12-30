// SPDX-License-Identifier: Apache-2.0
// Real board, unmodified core and real board ELF image. Do not force DUT state.
module kv32_de25_boot_tb;
  import kv32_pkg::*;
  localparam logic [31:0] TEST_TOHOST = RAM_BASE + 32'h1000;
  bit clk;
  logic [1:0] key = 2'b11; // configuration completes with no button held
  logic [7:0] leds;
  logic tx;
  int reset_edges = 0, epochs = 0, first_events = 0;
  bit saw_request;
  kv32_de25_top board (.CLOCK1_50(clk), .KEY(key), .LEDR(leds), .UART_TX(tx));
  always #10 clk <= ~clk;

  always @(posedge clk) begin
    if (board.rst) begin
      if (reset_edges == 0) epochs++;
      reset_edges++;
      saw_request = 0;
      if (board.ram_req_valid || board.ram_rsp_ready || board.event_valid)
        $fatal(1, "activity during common reset");
    end else begin
      if (reset_edges != 0 && reset_edges < 2) $fatal(1, "short common reset");
      reset_edges = 0;
      if (board.ram_req_valid && board.ram_req_ready && !saw_request) begin
        if (epochs < 1 || board.ram_req.addr != RESET_PC || !board.ram_req.instr)
          $fatal(1, "first request did not follow reset at RESET_PC");
        saw_request = 1;
      end
      if (board.event_valid && first_events < epochs) begin
        if (!saw_request) $fatal(1, "first event did not follow reset and a fetch");
        first_events++;
      end
    end
  end

  initial begin
    do @(posedge clk); while (!(board.ram_req_valid && board.ram_req_ready &&
           board.ram_req.write && board.ram_req.addr == TEST_TOHOST));
    if (board.ram_req.wdata != 1 || board.ram_req.wstrb != 4'hf)
      $fatal(1, "real GNU board firmware did not report PASS");
    #1;
    if (leds[2:1] != 2'b11 || board.ram.mem[1024] != 0)
      $fatal(1, "board LED or RAM committed on request acceptance");
    @(posedge clk);
    if (!board.ram_rsp_valid || !board.ram_rsp_ready || board.ram_rsp.error || leds[2:1] != 2'b11)
      $fatal(1, "real board firmware PASS did not reach successful response");
    #1;
    if (leds[2:1] != 2'b10 || board.ram.mem[1024] != 1 || !board.event_valid)
      $fatal(1, "board firmware store, retirement and PASS LED did not coincide");
    @(negedge clk);
    key[0] = 0;
    repeat (8) @(negedge clk);
    if (!board.rst || leds[2:1] != 2'b11 || board.ram.mem[1024] != 1)
      $fatal(1, "button reset did not clear LEDs while preserving RAM");
    key[0] = 1;
    wait (first_events == 2);
    if (epochs != 2) $fatal(1, "expected two reset epochs");
    $display("PASS: no-button power-up and button reset, first fetch/event after common reset, real GNU board firmware PASS response/retirement/LED");
    $finish;
  end

  initial begin #40000000; $fatal(1, "board boot watchdog; led=%b tx=%b", leds, tx); end
endmodule
