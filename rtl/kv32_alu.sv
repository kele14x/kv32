module kv32_alu (
  input  logic [2:0] funct3,
  input  logic alt,                     // SUB for 000, arithmetic shift for 101
  input  logic [31:0] lhs, rhs,
  output logic [31:0] result,
  output logic branch_taken
);
  logic eq, lt_signed, lt_unsigned;

  assign eq = (lhs == rhs);
  assign lt_signed = ($signed(lhs) < $signed(rhs));
  assign lt_unsigned = (lhs < rhs);

  always_comb begin
    case (funct3)
      3'b000: result = alt ? (lhs - rhs) : (lhs + rhs);
      3'b001: result = lhs << rhs[4:0];
      3'b010: result = {31'b0, lt_signed};
      3'b011: result = {31'b0, lt_unsigned};
      3'b100: result = lhs ^ rhs;
      3'b101: begin
        if (alt) result = $signed(lhs) >>> rhs[4:0];
        else     result = lhs >> rhs[4:0];
      end
      3'b110: result = lhs | rhs;
      3'b111: result = lhs & rhs;
      default: result = '0;
    endcase

    case (funct3)
      3'b000: branch_taken = eq;
      3'b001: branch_taken = !eq;
      3'b100: branch_taken = lt_signed;
      3'b101: branch_taken = !lt_signed;
      3'b110: branch_taken = lt_unsigned;
      3'b111: branch_taken = !lt_unsigned;
      default: branch_taken = 1'b0;
    endcase
  end
endmodule
