// Decode only the expanded RV32 instruction. IFU owns the raw encoding and
// instruction length; Commit/LSU own CSR permissions and memory access checks.
module kv32_decoder (
  input  logic [31:0] inst,
  output logic use_rs1, use_rs2, rd_write,
  output logic [31:0] immediate,
  output logic [2:0] alu_funct3,
  output logic alu_alt, alu_imm, alu_pc,
  output logic branch, jump, jump_reg,
  output kv32_pkg::commit_op_t op,
  output kv32_pkg::lsu_desc_t lsu,
  output kv32_pkg::csr_desc_t csr,
  output kv32_pkg::exception_t exception
);
  import kv32_pkg::*;

  logic [2:0] funct3;
  logic [6:0] funct7;
  logic [31:0] imm_i;
  logic legal;

  assign funct3 = inst[14:12];
  assign funct7 = inst[31:25];
  assign imm_i = {{20{inst[31]}}, inst[31:20]};

  always_comb begin
    use_rs1 = 1'b0;
    use_rs2 = 1'b0;
    rd_write = 1'b0;
    immediate = '0;
    alu_funct3 = '0;  // ADD, also used for LUI/AUIPC
    alu_alt = 1'b0;
    alu_imm = 1'b0;
    alu_pc = 1'b0;
    branch = 1'b0;
    jump = 1'b0;
    jump_reg = 1'b0;
    op = CM_OP_NORMAL;
    lsu = '0;
    csr = '0;
    exception = '0;
    legal = 1'b1;

    case (inst[6:0])
      7'h37, 7'h17: begin // LUI, AUIPC
        rd_write = 1'b1;
        immediate = {inst[31:12], 12'b0};
        alu_imm = 1'b1;
        alu_pc = (inst[6:0] == 7'h17);
      end
      7'h13: begin // OP-IMM
        use_rs1 = 1'b1;
        rd_write = 1'b1;
        immediate = imm_i;
        alu_funct3 = funct3;
        alu_imm = 1'b1;
        case (funct3)
          3'b001: legal = (funct7 == 7'h00);
          3'b101: begin
            legal = (funct7 == 7'h00) || (funct7 == 7'h20);
            alu_alt = (funct7 == 7'h20);
          end
          default: begin end
        endcase
      end
      7'h33: begin // OP
        use_rs1 = 1'b1;
        use_rs2 = 1'b1;
        rd_write = 1'b1;
        alu_funct3 = funct3;
        alu_alt = (funct7 == 7'h20);
        legal = (funct7 == 7'h00) || (alu_alt && ((funct3 == 3'b000) || (funct3 == 3'b101)));
      end
      7'h63: begin // Branch
        use_rs1 = 1'b1;
        use_rs2 = 1'b1;
        immediate = {{19{inst[31]}}, inst[31], inst[7], inst[30:25], inst[11:8], 1'b0};
        alu_funct3 = funct3;
        branch = 1'b1;
        legal = (funct3 != 3'b010) && (funct3 != 3'b011);
      end
      7'h6f: begin // JAL
        rd_write = 1'b1;
        immediate = {{11{inst[31]}}, inst[31], inst[19:12], inst[20], inst[30:21], 1'b0};
        jump = 1'b1;
      end
      7'h67: begin // JALR
        use_rs1 = 1'b1;
        rd_write = 1'b1;
        immediate = imm_i;
        jump = 1'b1;
        jump_reg = 1'b1;
        legal = (funct3 == 3'b000);
      end
      7'h03: begin // Load
        use_rs1 = 1'b1;
        rd_write = 1'b1;
        immediate = imm_i;
        op = CM_OP_LSU;
        lsu.kind = PMA_LOAD;
        lsu.size = funct3[1:0];
        lsu.is_unsigned = funct3[2];
        case (funct3)
          3'b000, 3'b001, 3'b010, 3'b100, 3'b101: begin end
          default: legal = 1'b0;
        endcase
      end
      7'h23: begin // Store
        use_rs1 = 1'b1;
        use_rs2 = 1'b1;
        immediate = {{20{inst[31]}}, inst[31:25], inst[11:7]};
        op = CM_OP_LSU;
        lsu.kind = PMA_STORE;
        lsu.size = funct3[1:0];
        legal = (funct3 <= 3'b010);
      end
      7'h2f: begin // Word atomics; aq/rl never affect legality.
        use_rs1 = 1'b1;
        use_rs2 = 1'b1;
        rd_write = 1'b1;
        op = CM_OP_LSU;
        lsu.kind = PMA_AMO;
        lsu.size = 2'd2;
        lsu.aq = inst[26];
        lsu.rl = inst[25];
        legal = (funct3 == 3'b010);
        case (inst[31:27])
          5'b00010: begin
            lsu.kind = PMA_LR;
            use_rs2 = 1'b0;
            legal = legal && (inst[24:20] == 5'd0);
          end
          5'b00011: lsu.kind = PMA_SC;
          5'b00001: lsu.amo_op = AMO_SWAP;
          5'b00000: lsu.amo_op = AMO_ADD;
          5'b00100: lsu.amo_op = AMO_XOR;
          5'b01100: lsu.amo_op = AMO_AND;
          5'b01000: lsu.amo_op = AMO_OR;
          5'b10000: lsu.amo_op = AMO_MIN;
          5'b10100: lsu.amo_op = AMO_MAX;
          5'b11000: lsu.amo_op = AMO_MINU;
          5'b11100: lsu.amo_op = AMO_MAXU;
          default: legal = 1'b0;
        endcase
      end
      7'h0f: begin // All base FENCE configurations are legal; not FENCE.I.
        op = CM_OP_FENCE;
        legal = (funct3 == 3'b000);
      end
      7'h73: begin // SYSTEM
        case (funct3)
          3'b000: begin
            case (inst)
              32'h00000073: exception = '{valid: 1'b1, cause: 4'd11, tval: 32'b0};
              32'h00100073: exception = '{valid: 1'b1, cause: 4'd3, tval: 32'b0};
              32'h30200073: op = CM_OP_MRET;
              32'h10500073: begin end // WFI is a retiring NOP.
              default: legal = 1'b0;
            endcase
          end
          3'b001, 3'b010, 3'b011, 3'b101, 3'b110, 3'b111: begin
            op = CM_OP_CSR;
            use_rs1 = !funct3[2];
            if (funct3[2]) immediate = {27'b0, inst[19:15]};
            rd_write = 1'b1;
            csr.addr = inst[31:20];
            case (funct3[1:0])
              2'b01: csr.op = CSR_WRITE;
              2'b10: csr.op = CSR_SET;
              default: csr.op = CSR_CLEAR;
            endcase
            csr.read_en = (csr.op != CSR_WRITE) || (inst[11:7] != 5'd0);
            csr.write_en = (csr.op == CSR_WRITE) || (inst[19:15] != 5'd0);
          end
          default: legal = 1'b0;
        endcase
      end
      default: legal = 1'b0;
    endcase

    if (!legal) exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
  end
endmodule
