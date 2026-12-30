`timescale 1ns/1ps
// Questa testbench for the DE25-Nano FPGA top-level (kv32_de25_top).
//
// The synthesizable RAM is initialized from firmware.hex (the same image used
// for the FPGA M20K initialization), so this simulates the FPGA "load" at the
// RTL level: 50 MHz board clock, Agilex 5 reset release + KEY[0] reset path,
// 115200 8N1 UART TX, and active-low status LEDs. The firmware prints a fixed transcript and
// writes 1 to tohost (0x80001000) to indicate PASS.
//
// Run from a directory containing firmware.hex (see the Questa flow in
// fpga/de25_nano/). Expected result: "KV32_QUESTA_PASS".
module kv32_de25_tb;
  logic CLOCK1_50 = 1'b0;
  logic [1:0] KEY = 2'b11;
  logic [7:0] LEDR;
  logic UART_TX;

  kv32_de25_top dut (
    .CLOCK1_50, .KEY, .LEDR, .UART_TX
  );

  always #10 CLOCK1_50 = ~CLOCK1_50; // 50 MHz

  localparam time BIT_NS = 434 * 20; // UART_DIV = 434 clocks per bit
  localparam string EXPECTED = {
    "KV32 M1 firmware\n",
    "bss/stack ok\n",
    "ecall ok\n",
    "atomic ok: 0x0000012c\n",
    "soft irq ok\n",
    "timer irq ok\n",
    "ext irq skipped (no board source)\n",
    "PASS\n"
  };

  string transcript = "";
  int unsigned chars = 0;
  bit fail_seen = 1'b0;
  bit pass_seen = 1'b0;

  // Decode UART frames on the internal TX signal (8N1, LSB first).
  task automatic uart_receive(output byte c);
    @(negedge UART_TX);
    #(BIT_NS / 2); // middle of start bit
    if (UART_TX !== 1'b0) $fatal(1, "UART: bad start bit");
    for (int i = 0; i < 8; i++) begin
      #(BIT_NS);
      c[i] = UART_TX;
    end
    #(BIT_NS); // middle of stop bit
    if (UART_TX !== 1'b1) $fatal(1, "UART: bad stop bit");
  endtask

  initial begin : uart_monitor
    byte c;
    forever begin
      uart_receive(c);
      transcript = {transcript, $sformatf("%c", c)};
      chars++;
      $write("%c", c);
      $fflush();
      if (transcript.len() >= 5 &&
          transcript.substr(transcript.len() - 5, transcript.len() - 1) == "PASS\n")
        pass_seen = 1'b1;
    end
  end

  // Status LEDs are active-low; FAIL must never assert outside reset.
  always @(posedge CLOCK1_50) begin
    if (dut.rst === 1'b0) begin
      if (LEDR[7:3] !== 5'b11111) $fatal(1, "LEDR[7:3] not off: %b", LEDR);
      if (LEDR[2] === 1'b0) begin
        fail_seen = 1'b1;
        $display("\nERROR: firmware FAIL LED asserted");
      end
    end
  end

  task automatic wait_for_pass(input int unsigned run);
    if (fail_seen) $fatal(1, "run %0d: firmware reported failure", run);
    wait (pass_seen === 1'b1 || fail_seen === 1'b1);
    if (fail_seen) $fatal(1, "run %0d: firmware reported failure", run);
    // Wait for the final tohost store to update the LEDs.
    wait (dut.pass_q === 1'b1 || fail_seen === 1'b1);
    #1;
    if (transcript != EXPECTED) begin
      $display("run %0d: TRANSCRIPT MISMATCH", run);
      $display("got:\n%0s", transcript);
      $display("expected:\n%0s", EXPECTED);
      $fatal(1, "run %0d: UART transcript mismatch", run);
    end
    if (LEDR[1] !== 1'b0) $fatal(1, "run %0d: PASS LED (LEDR[1]) not lit: %b", run, LEDR);
    if (LEDR[2] !== 1'b1) $fatal(1, "run %0d: FAIL LED (LEDR[2]) unexpectedly lit: %b", run, LEDR);
    if (LEDR[7:3] !== 5'b11111) $fatal(1, "run %0d: LEDR[7:3] not off: %b", run, LEDR);
    if (LEDR[0] !== 1'b1) $display("note: heartbeat LEDR[0]=%b", LEDR[0]);
    $display("run %0d PASS: %0d UART chars, LEDs=%b", run, chars, LEDR);
  endtask

  initial begin : timeout
    #50_000_000; // 50 ms simulated
    $display("\nERROR: timeout; transcript so far:\n%0s", transcript);
    $fatal(1, "kv32_de25_tb timeout");
  end

  initial begin : main_test
    // ---- Run 1: reset release after configuration ----
    #1;
    if (dut.rst !== 1'b1) $fatal(1, "reset must be asserted at power-up");
    wait (dut.rst === 1'b0);
    wait_for_pass(1);
    if (dut.heartbeat_q == 26'd0) $fatal(1, "heartbeat counter is not running");

    // ---- Run 2: assert reset via KEY[0]; RAM survives, firmware reruns ----
    KEY[0] = 1'b0;
    repeat (8) @(posedge CLOCK1_50);
    if (dut.rst !== 1'b1) $fatal(1, "reset synchronizer did not assert reset");
    if (LEDR[1] !== 1'b1 || LEDR[2] !== 1'b1)
      $fatal(1, "status LEDs not cleared during reset: %b", LEDR);
    if (UART_TX !== 1'b1) $fatal(1, "UART TX not idle high during reset");
    transcript = "";
    chars = 0;
    pass_seen = 1'b0;
    KEY[0] = 1'b1;
    wait (dut.rst === 1'b0);
    wait_for_pass(2);

    $display("KV32_QUESTA_PASS");
    $finish;
  end
endmodule
