module kv32_exu #(
  parameter bit TRACE_EN = 1'b1
) (
  input  logic clk,
  input  logic rst,
  input  logic flush,
  input  logic operands_ready,
  input  logic in_valid,
  output logic in_ready,
  input  kv32_pkg::if_ex_t in_payload,
  output logic out_valid,
  input  logic out_ready,
  output kv32_pkg::ex_cm_t out_payload,
  output logic [4:0] rs1_addr, rs2_addr,
  input  logic [31:0] rs1_data, rs2_data,
  output logic redirect_valid,
  output logic [31:0] redirect_pc
);
  import kv32_pkg::*;

  logic valid_q;
  if_ex_t payload_q;
  logic in_fire, out_fire;
  logic use_rs1, use_rs2, rd_write, sources_enabled;
  logic [31:0] immediate;
  logic [2:0] alu_funct3;
  logic alu_alt, alu_imm, alu_pc, branch, jump, jump_reg;
  logic [31:0] source1, source2, alu_lhs, alu_rhs, alu_result;
  logic [31:0] seq_pc, base_plus_imm, control_target;
  logic branch_taken, changes_path;
  commit_op_t op;
  lsu_desc_t lsu;
  csr_desc_t csr;
  exception_t decoded_exception, exception;

  assign out_valid = !rst && !flush && valid_q && operands_ready;
  assign out_fire = out_valid && out_ready;
  assign in_ready = !rst && !flush && !redirect_valid && (!valid_q || out_fire);
  assign in_fire = in_valid && in_ready;
  assign redirect_valid = out_fire && changes_path && !exception.valid;
  assign redirect_pc = redirect_valid ? control_target : 32'b0;

  always_ff @(posedge clk) begin
    if (rst || flush) begin
      valid_q <= 1'b0;
    end else if (in_fire) begin
      valid_q <= 1'b1;
      payload_q <= in_payload;
    end else if (out_fire) begin
      valid_q <= 1'b0;
    end
  end

  kv32_decoder u_decoder (
    .inst(payload_q.inst),
    .use_rs1, .use_rs2, .rd_write, .immediate,
    .alu_funct3, .alu_alt, .alu_imm, .alu_pc, .branch, .jump, .jump_reg,
    .op, .lsu, .csr, .exception(decoded_exception)
  );

  // Read from the held instruction, not the incoming instruction. Data can
  // change while an older instruction runs; Commit only exposes the result
  // after retirement, and must keep the operands stable under backpressure.
  assign sources_enabled = valid_q && payload_q.inst_valid &&
                           !payload_q.exception.valid && !decoded_exception.valid;
  assign rs1_addr = (sources_enabled && use_rs1) ? payload_q.inst[19:15] : 5'd0;
  assign rs2_addr = (sources_enabled && use_rs2) ? payload_q.inst[24:20] : 5'd0;
  assign source1 = (rs1_addr != 5'd0) ? rs1_data : 32'b0;
  assign source2 = (rs2_addr != 5'd0) ? rs2_data : 32'b0;
  assign alu_lhs = alu_pc ? payload_q.pc : source1;
  assign alu_rhs = alu_imm ? immediate : source2;

  kv32_alu u_alu (
    .funct3(alu_funct3), .alt(alu_alt), .lhs(alu_lhs), .rhs(alu_rhs),
    .result(alu_result), .branch_taken
  );

  assign seq_pc = payload_q.pc + (payload_q.is_compressed ? 32'd2 : 32'd4);
  // Atomic instructions decode with a zero immediate, so this also gives rs1.
  assign base_plus_imm = source1 + immediate;
  assign control_target = jump_reg ? (base_plus_imm & 32'hffff_fffe) : (payload_q.pc + immediate);
  assign changes_path = jump || (branch && branch_taken);

  always_comb begin
    exception = payload_q.exception;
    if (!payload_q.exception.valid) begin
      if (!payload_q.inst_valid) begin
        // IFU never sends a missing instruction without an exception.
        exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
      end else if (decoded_exception.valid) begin
        exception = decoded_exception;
      end else if (changes_path && control_target[0]) begin
        exception = '{valid: 1'b1, cause: 4'd0, tval: control_target};
      end else begin
        exception = '0;
      end
    end
  end

  always_comb begin
    out_payload = '0;
    if (valid_q) begin
      out_payload.pc = payload_q.pc;
      out_payload.next_pc = seq_pc;
      out_payload.exception = exception;
      if (TRACE_EN) begin
        out_payload.inst_valid = payload_q.inst_valid;
        out_payload.raw_inst = payload_q.inst_valid ? payload_q.raw_inst : 32'b0;
        out_payload.rs1_addr = rs1_addr;
        out_payload.rs1_data = source1;
        out_payload.rs2_addr = rs2_addr;
        out_payload.rs2_data = source2;
      end

      if (!exception.valid) begin
        out_payload.op = op;
        // Writeback intent is not an architectural write; Commit filters x0.
        out_payload.rd_write = rd_write;
        if (rd_write) out_payload.rd_addr = payload_q.inst[11:7];
        case (op)
          CM_OP_NORMAL: begin
            if (changes_path) out_payload.next_pc = control_target;
            if (rd_write) out_payload.rd_data = jump ? seq_pc : alu_result;
          end
          CM_OP_LSU: begin
            out_payload.lsu = lsu;
            out_payload.lsu.addr = base_plus_imm;
            out_payload.lsu.store_data = source2;
          end
          CM_OP_CSR: begin
            out_payload.csr = csr;
            out_payload.csr.src = use_rs1 ? source1 : immediate;
          end
          default: begin end // MRET and FENCE need no other descriptor.
        endcase
      end
    end
  end

`ifndef SYNTHESIS
  // A two-edge property has no antecedent at the first sampled edge.
  bit sim_history_valid;
  initial sim_history_valid = 1'b0;
  always @(posedge clk) sim_history_valid <= 1'b1;
  assert property (@(posedge clk)
    sim_history_valid && $past(!rst && !flush && valid_q && !out_fire) |-> valid_q && $stable(payload_q))
    else $fatal(1, "EXU lost or overwrote a held IF/EX instruction");
  assert property (@(posedge clk)
    sim_history_valid && $past(out_valid && !out_ready) |-> rst || flush || (out_valid && $stable(out_payload)))
    else $fatal(1, "EXU EX/CM changed under backpressure: check operands_ready and GPR lifetime");
  assert property (@(posedge clk)
    sim_history_valid && $past(in_fire) |-> valid_q && (payload_q == $past(in_payload)))
    else $fatal(1, "EXU did not latch the accepted instruction");
  assert property (@(posedge clk)
    sim_history_valid && $past(rst || flush || (out_fire && !in_fire)) |-> !valid_q)
    else $fatal(1, "EXU did not clear its slot");

  always @(posedge clk) begin
    if (rst || flush) begin
      assert (!in_ready && !out_valid && !redirect_valid) else $fatal(1, "EXU reset/flush handshake");
    end else begin
      if (out_valid && out_payload.exception.valid) begin
        assert (!out_payload.rd_write && (out_payload.op == CM_OP_NORMAL) &&
                (out_payload.lsu == '0) && (out_payload.csr == '0) && !redirect_valid)
          else $fatal(1, "EXU exposed ordinary side effects on an exception");
      end
      if (redirect_valid) begin
        assert (out_fire && !in_ready && !redirect_pc[0] && (out_payload.next_pc == redirect_pc))
          else $fatal(1, "EXU redirect must deliver only the redirecting instruction");
      end
    end
  end
`endif
endmodule
