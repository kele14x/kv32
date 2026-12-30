module kv32_gpr (
  input  logic clk,
  input  logic rst,
  input  logic [4:0] rs1_addr, rs2_addr,
  output logic [31:0] rs1_data, rs2_data,
  input  logic rd_write,
  input  logic [4:0] rd_addr,
  input  logic [31:0] rd_data
);
  logic [31:0] regs_q [0:31];

  // No write-data bypass. Commit supplies rd_write only at successful retirement.
  assign rs1_data = (rs1_addr == 5'd0) ? 32'b0 : regs_q[rs1_addr];
  assign rs2_data = (rs2_addr == 5'd0) ? 32'b0 : regs_q[rs2_addr];

  always_ff @(posedge clk) begin
    if (rst) begin
      for (int i = 0; i < 32; i++) regs_q[i] <= '0;
    end else if (rd_write && (rd_addr != 5'd0)) begin
      regs_q[rd_addr] <= rd_data;
    end
  end

`ifndef SYNTHESIS
  always @(posedge clk) begin
    if (!rst) begin
      assert (regs_q[0] == 32'b0) else $fatal(1, "GPR x0 storage changed");
      assert ((rs1_addr != 5'd0) || (rs1_data == 32'b0)) else $fatal(1, "GPR rs1 x0 read");
      assert ((rs2_addr != 5'd0) || (rs2_data == 32'b0)) else $fatal(1, "GPR rs2 x0 read");
    end
  end
`endif
endmodule
