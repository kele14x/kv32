module kv32_compressed (
  input  logic [15:0] insn,
  output logic [31:0] expanded,
  output logic illegal
);
  logic [4:0] rd, rs2, rs1p, rs2p;
  logic [11:0] imm;
  logic [12:1] branch_imm;
  logic [20:1] jump_imm;

  function automatic logic [31:0] enc_i(
    input logic [11:0] value, input logic [4:0] source,
    input logic [2:0] funct3, input logic [4:0] dest, input logic [6:0] opcode
  );
    return {value, source, funct3, dest, opcode};
  endfunction

  function automatic logic [31:0] enc_r(
    input logic [6:0] funct7, input logic [2:0] funct3,
    input logic [4:0] dest, source1, source2
  );
    return {funct7, source2, source1, funct3, dest, 7'h33};
  endfunction

  always_comb begin
    rd = insn[11:7];
    rs2 = insn[6:2];
    rs1p = {2'b01, insn[9:7]};
    rs2p = {2'b01, insn[4:2]};
    imm = {{6{insn[12]}}, insn[12], insn[6:2]};
    branch_imm = {{4{insn[12]}}, insn[12], insn[6:5], insn[2], insn[11:10], insn[4:3]};
    jump_imm = {{9{insn[12]}}, insn[12], insn[8], insn[10:9], insn[6],
                insn[7], insn[2], insn[11], insn[5:3]};
    expanded = 32'b0;
    illegal = 1'b0;
    case (insn[1:0])
      2'b00: begin
        case (insn[15:13])
          3'b000: begin
            imm = {2'b0, insn[10:7], insn[12:11], insn[5], insn[6], 2'b0};
            expanded = enc_i(imm, 5'd2, 3'b000, rs2p, 7'h13);
            illegal = (imm == 0);
          end
          3'b010: begin
            imm = {5'b0, insn[5], insn[12:10], insn[6], 2'b0};
            expanded = enc_i(imm, rs1p, 3'b010, rs2p, 7'h03);
          end
          3'b110: begin
            imm = {5'b0, insn[5], insn[12:10], insn[6], 2'b0};
            expanded = {imm[11:5], rs2p, rs1p, 3'b010, imm[4:0], 7'h23};
          end
          default: illegal = 1'b1;
        endcase
      end
      2'b01: begin
        case (insn[15:13])
          3'b000: expanded = enc_i(imm, rd, 3'b000, rd, 7'h13);
          3'b001, 3'b101: begin
            expanded = {jump_imm[20], jump_imm[10:1], jump_imm[11], jump_imm[19:12],
                        (insn[15:13] == 3'b001) ? 5'd1 : 5'd0, 7'h6f};
          end
          3'b010: expanded = enc_i(imm, 5'd0, 3'b000, rd, 7'h13);
          3'b011: begin
            if (rd == 5'd2) begin
              imm = {{2{insn[12]}}, insn[12], insn[4:3], insn[5], insn[2], insn[6], 4'b0};
              expanded = enc_i(imm, 5'd2, 3'b000, 5'd2, 7'h13);
              illegal = (imm == 0);
            end else begin
              expanded = {{14{insn[12]}}, insn[12], insn[6:2], rd, 7'h37};
              illegal = (imm == 0);
            end
          end
          3'b100: begin
            case (insn[11:10])
              2'b00, 2'b01: begin
                expanded = enc_i({insn[10] ? 7'h20 : 7'h00, insn[6:2]},
                                 rs1p, 3'b101, rs1p, 7'h13);
                illegal = insn[12];
              end
              2'b10: expanded = enc_i(imm, rs1p, 3'b111, rs1p, 7'h13);
              2'b11: begin
                case (insn[6:5])
                  2'b00: expanded = enc_r(7'h20, 3'b000, rs1p, rs1p, rs2p);
                  2'b01: expanded = enc_r(7'h00, 3'b100, rs1p, rs1p, rs2p);
                  2'b10: expanded = enc_r(7'h00, 3'b110, rs1p, rs1p, rs2p);
                  2'b11: expanded = enc_r(7'h00, 3'b111, rs1p, rs1p, rs2p);
                endcase
                illegal = insn[12];
              end
            endcase
          end
          3'b110, 3'b111: begin
            expanded = {branch_imm[12], branch_imm[10:5], 5'd0, rs1p,
                        (insn[15:13] == 3'b110) ? 3'b000 : 3'b001,
                        branch_imm[4:1], branch_imm[11], 7'h63};
          end
        endcase
      end
      2'b10: begin
        case (insn[15:13])
          3'b000: begin
            expanded = enc_i({7'b0, insn[6:2]}, rd, 3'b001, rd, 7'h13);
            illegal = insn[12];
          end
          3'b010: begin
            imm = {4'b0, insn[3:2], insn[12], insn[6:4], 2'b0};
            expanded = enc_i(imm, 5'd2, 3'b010, rd, 7'h03);
            illegal = (rd == 0);
          end
          3'b100: begin
            if (rs2 == 0) begin
              if (insn[12] && (rd == 0)) expanded = 32'h00100073;
              else begin
                expanded = enc_i(12'b0, rd, 3'b000, insn[12] ? 5'd1 : 5'd0, 7'h67);
                illegal = (rd == 0);
              end
            end else expanded = enc_r(7'b0, 3'b000, rd, insn[12] ? rd : 5'd0, rs2);
          end
          3'b110: begin
            imm = {4'b0, insn[8:7], insn[12:9], 2'b0};
            expanded = {imm[11:5], rs2, 5'd2, 3'b010, imm[4:0], 7'h23};
          end
          default: illegal = 1'b1;
        endcase
      end
      default: illegal = 1'b1;
    endcase
    if (illegal) expanded = 32'b0;
  end
endmodule
