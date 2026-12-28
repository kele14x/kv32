module kv32_compressed_tb;
  logic [15:0] insn;
  logic [31:0] expanded;
  logic illegal;
  logic [31:0] expected [0:65535];
  string vectors;

  kv32_compressed dut (.insn, .expanded, .illegal);

  initial begin
    if (!$value$plusargs("vectors=%s", vectors)) $fatal(1, "Missing decoder vectors");
    $readmemh(vectors, expected);
    for (int unsigned index = 0; index < 65536; index++) begin
      insn = 16'(index);
      #1;
      assert ((expanded === expected[index]) && (illegal === (expected[index] == 0)))
        else $fatal(1, "Compressed decode %04x: got %08x illegal=%0d, expected %08x",
                    insn, expanded, illegal, expected[index]);
    end
    $display("PASS: all 65536 compressed decoder inputs");
    $finish;
  end
endmodule
