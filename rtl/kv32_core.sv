// With TRACE_EN=0, the trace port stays zero and internal trace registers have no loads,
// so synthesis can prune them entirely; event_valid (1 bit) remains.
// Simulation assertions check internal trace_q and are unaffected by this parameter.
module kv32_core #(
  parameter bit TRACE_EN = 1'b1
) (
  input  logic clk,
  input  logic rst,
  input  logic irq_msip,
  input  logic irq_mtip,
  input  logic irq_meip,
  output logic req_valid,
  input  logic req_ready,
  output kv32_pkg::mem_req_t req,
  input  logic rsp_valid,
  output logic rsp_ready,
  input  kv32_pkg::mem_rsp_t rsp,
  output logic pma_valid,
  output kv32_pkg::pma_req_t pma,
  input  logic pma_allow,
  output logic event_valid,
  output kv32_pkg::trace_t trace
);
  import kv32_pkg::*;

  typedef enum logic [3:0] {
    ST_BOUNDARY, ST_FETCH_REQ, ST_FETCH_WAIT, ST_DECODE, ST_EXECUTE,
    ST_MEMORY_REQ, ST_MEMORY_WAIT, ST_AMO_EXECUTE, ST_AMO_WRITE_REQ,
    ST_AMO_WRITE_WAIT, ST_COMMIT, ST_TRAP, ST_FETCH_CHECK
  } state_t;

  typedef enum logic [5:0] {
    OP_ILLEGAL, OP_LUI, OP_AUIPC,
    OP_ADDI, OP_SLTI, OP_SLTIU, OP_XORI, OP_ORI, OP_ANDI,
    OP_SLLI, OP_SRLI, OP_SRAI,
    OP_ADD, OP_SUB, OP_SLL, OP_SLT, OP_SLTU,
    OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND,
    OP_LB, OP_LH, OP_LW, OP_LBU, OP_LHU, OP_SB, OP_SH, OP_SW,
    OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU,
    OP_JAL, OP_JALR, OP_FENCE, OP_ECALL, OP_EBREAK, OP_WFI, OP_MRET,
    OP_CSRRW, OP_CSRRS, OP_CSRRC, OP_CSRRWI, OP_CSRRSI, OP_CSRRCI,
    OP_LR, OP_SC, OP_AMOADD, OP_AMOSWAP, OP_AMOXOR, OP_AMOAND, OP_AMOOR,
    OP_AMOMIN, OP_AMOMAX, OP_AMOMINU, OP_AMOMAXU
  } op_t;

  state_t state_q;
  op_t op_q, decoded_op;
  logic [31:0] gpr_q [0:31];
  logic [31:0] pc_q, inst_pc_q, inst_word_q, inst_raw_q;
  logic [2:0] inst_bytes_q;
  logic inst_valid_q, fetch_second_q;
  logic [15:0] fetch_halfword;
  logic [31:0] compressed_word;
  logic compressed_illegal;

  assign fetch_halfword = req_q.addr[1] ? rsp.rdata[31:16] : rsp.rdata[15:0];
  kv32_compressed u_compressed (
    .insn(fetch_halfword), .expanded(compressed_word), .illegal(compressed_illegal)
  );
  logic [4:0] rs1_addr_q, rs2_addr_q, rd_addr_q;
  logic [31:0] rs1_data_q, rs2_data_q;
  logic [31:0] immediate_q, decoded_immediate;
  logic decoded_rs1, decoded_rs2, decoded_rd;
  logic [31:0] result_q, next_pc_q, mem_addr_q, mem_rdata_q;
  logic [31:0] trap_cause_q, trap_tval_q;
  logic trap_interrupt_q, irq_eligible;
  logic [31:0] irq_cause;
  logic is_csr, is_csr_imm;
  logic csr_valid, csr_read, csr_write, csr_legal;
  logic retire, trap_enter, mret;
  logic [11:0] csr_addr;
  logic [31:0] csr_source, csr_wdata, csr_rdata, csr_wvalue;
  logic [31:0] csr_mtvec, csr_mepc;
  logic [31:0] post_mstatus, post_mepc, post_mcause, post_mtval;
  logic [31:0] commit_wb;
  logic [63:0] order_q;
  logic event_valid_q;
  mem_req_t req_q;
  trace_t trace_q, event_trace;
  logic req_fire, rsp_fire;
  logic [31:0] effective_addr, control_target, alu_result;
  logic [31:0] shifted_rdata, load_result;
  logic branch_taken, is_load, is_store, mem_aligned;
  logic is_lr, is_sc, is_amo, is_atomic;
  logic reservation_valid_q;
  logic [29:0] reservation_addr_q;
  logic [31:0] amo_result;
  logic [1:0] mem_size;
  logic [3:0] mem_mask;
  pma_kind_t mem_kind;

  assign req_fire = req_valid && req_ready;
  assign rsp_fire = rsp_valid && rsp_ready;
  assign event_valid = !rst && event_valid_q;
  assign trace = TRACE_EN ? trace_q : trace_t'('0);
  assign effective_addr = is_atomic ? rs1_data_q : (rs1_data_q + immediate_q);
  assign control_target = (op_q == OP_JALR)
                        ? (effective_addr & 32'hfffffffe)
                        : (inst_pc_q + immediate_q);
  assign branch_taken = ((op_q == OP_BEQ) && (rs1_data_q == rs2_data_q))
                     || ((op_q == OP_BNE) && (rs1_data_q != rs2_data_q))
                     || ((op_q == OP_BLT) && ($signed(rs1_data_q) < $signed(rs2_data_q)))
                     || ((op_q == OP_BGE) && ($signed(rs1_data_q) >= $signed(rs2_data_q)))
                     || ((op_q == OP_BLTU) && (rs1_data_q < rs2_data_q))
                     || ((op_q == OP_BGEU) && (rs1_data_q >= rs2_data_q));
  assign is_load = (op_q == OP_LB) || (op_q == OP_LH) || (op_q == OP_LW)
                || (op_q == OP_LBU) || (op_q == OP_LHU);
  assign is_store = (op_q == OP_SB) || (op_q == OP_SH) || (op_q == OP_SW);
  assign is_lr = (op_q == OP_LR);
  assign is_sc = (op_q == OP_SC);
  assign is_amo = (op_q == OP_AMOADD) || (op_q == OP_AMOSWAP)
               || (op_q == OP_AMOXOR) || (op_q == OP_AMOAND) || (op_q == OP_AMOOR)
               || (op_q == OP_AMOMIN) || (op_q == OP_AMOMAX)
               || (op_q == OP_AMOMINU) || (op_q == OP_AMOMAXU);
  assign is_atomic = is_lr || is_sc || is_amo;
  assign mem_kind = is_lr ? PMA_LR : is_sc ? PMA_SC : is_amo ? PMA_AMO
                 : is_load ? PMA_LOAD : PMA_STORE;
  assign shifted_rdata = rsp.rdata >> {mem_addr_q[1:0], 3'b000};
  assign is_csr_imm = (op_q == OP_CSRRWI) || (op_q == OP_CSRRSI) || (op_q == OP_CSRRCI);
  assign is_csr = (op_q == OP_CSRRW) || (op_q == OP_CSRRS) || (op_q == OP_CSRRC)
               || is_csr_imm;
  assign csr_valid = !rst && is_csr
                  && ((state_q == ST_EXECUTE) || (state_q == ST_COMMIT));
  assign csr_addr = csr_valid ? inst_word_q[31:20] : 12'b0;
  assign csr_source = is_csr_imm ? immediate_q : rs1_data_q;
  assign retire = !rst && (state_q == ST_COMMIT);
  assign trap_enter = !rst && (state_q == ST_TRAP);
  assign mret = retire && (op_q == OP_MRET);

  // The old CSR value bypasses the execution result register; writeback and trace sample it on the COMMIT edge.
  assign commit_wb = is_csr ? csr_rdata : result_q;

  always_comb begin
    csr_read = 1'b0;
    csr_write = 1'b0;
    csr_wdata = '0;
    if (csr_valid) begin
      case (op_q)
        OP_CSRRW, OP_CSRRWI: begin
          csr_read = (rd_addr_q != 5'd0);
          csr_write = 1'b1;
          csr_wdata = csr_source;
        end
        OP_CSRRS, OP_CSRRSI: begin
          csr_read = 1'b1;
          csr_write = (inst_word_q[19:15] != 5'd0);
          csr_wdata = csr_rdata | csr_source;
        end
        OP_CSRRC, OP_CSRRCI: begin
          csr_read = 1'b1;
          csr_write = (inst_word_q[19:15] != 5'd0);
          csr_wdata = csr_rdata & ~csr_source;
        end
        default: begin end
      endcase
    end
  end

  // write expresses access intent; the bank writes only on legal retirement and exclusively owns CSR and counter state.
  kv32_csr u_csr (
    .clk,
    .rst,
    .irq_msip,
    .irq_mtip,
    .irq_meip,
    .irq_eligible,
    .irq_cause,
    .csr_valid,
    .csr_addr,
    .csr_write,
    .csr_wdata,
    .retire,
    .trap_enter,
    .mret,
    .trap_pc(inst_pc_q),
    .trap_cause(trap_cause_q),
    .trap_tval(trap_tval_q),
    .csr_legal,
    .csr_rdata,
    .csr_wvalue,
    .mtvec(csr_mtvec),
    .mepc(csr_mepc),
    .post_mstatus,
    .post_mepc,
    .post_mcause,
    .post_mtval
  );

  always_comb begin
    mem_size = 2'd2;
    mem_mask = 4'hf;
    mem_aligned = (effective_addr[1:0] == 2'b00);
    case (op_q)
      OP_LB, OP_LBU, OP_SB: begin
        mem_size = 2'd0;
        mem_mask = 4'h1 << effective_addr[1:0];
        mem_aligned = 1'b1;
      end
      OP_LH, OP_LHU, OP_SH: begin
        mem_size = 2'd1;
        mem_mask = 4'h3 << effective_addr[1:0];
        mem_aligned = (effective_addr[0] == 1'b0);
      end
      default: begin end
    endcase

    case (op_q)
      OP_LB: load_result = {{24{shifted_rdata[7]}}, shifted_rdata[7:0]};
      OP_LH: load_result = {{16{shifted_rdata[15]}}, shifted_rdata[15:0]};
      OP_LBU: load_result = {24'b0, shifted_rdata[7:0]};
      OP_LHU: load_result = {16'b0, shifted_rdata[15:0]};
      default: load_result = shifted_rdata;
    endcase
  end

  always_comb begin
    decoded_op = OP_ILLEGAL;
    case (inst_word_q[6:0])
      7'h37: decoded_op = OP_LUI;
      7'h17: decoded_op = OP_AUIPC;
      7'h13: begin
        case (inst_word_q[14:12])
          3'b000: decoded_op = OP_ADDI;
          3'b010: decoded_op = OP_SLTI;
          3'b011: decoded_op = OP_SLTIU;
          3'b100: decoded_op = OP_XORI;
          3'b110: decoded_op = OP_ORI;
          3'b111: decoded_op = OP_ANDI;
          3'b001: begin
            if (inst_word_q[31:25] == 7'h00) decoded_op = OP_SLLI;
          end
          3'b101: begin
            case (inst_word_q[31:25])
              7'h00: decoded_op = OP_SRLI;
              7'h20: decoded_op = OP_SRAI;
              default: begin end
            endcase
          end
        endcase
      end
      7'h33: begin
        case (inst_word_q[31:25])
          7'h00: begin
            case (inst_word_q[14:12])
              3'b000: decoded_op = OP_ADD;
              3'b001: decoded_op = OP_SLL;
              3'b010: decoded_op = OP_SLT;
              3'b011: decoded_op = OP_SLTU;
              3'b100: decoded_op = OP_XOR;
              3'b101: decoded_op = OP_SRL;
              3'b110: decoded_op = OP_OR;
              3'b111: decoded_op = OP_AND;
            endcase
          end
          7'h20: begin
            case (inst_word_q[14:12])
              3'b000: decoded_op = OP_SUB;
              3'b101: decoded_op = OP_SRA;
              default: begin end
            endcase
          end
          default: begin end
        endcase
      end
      7'h03: begin
        case (inst_word_q[14:12])
          3'b000: decoded_op = OP_LB;
          3'b001: decoded_op = OP_LH;
          3'b010: decoded_op = OP_LW;
          3'b100: decoded_op = OP_LBU;
          3'b101: decoded_op = OP_LHU;
          default: begin end
        endcase
      end
      7'h23: begin
        case (inst_word_q[14:12])
          3'b000: decoded_op = OP_SB;
          3'b001: decoded_op = OP_SH;
          3'b010: decoded_op = OP_SW;
          default: begin end
        endcase
      end
      7'h2f: begin
        if (inst_word_q[14:12] == 3'b010) begin
          case (inst_word_q[31:27])
            5'b00010: begin
              if (inst_word_q[24:20] == 5'b0) decoded_op = OP_LR;
            end
            5'b00011: decoded_op = OP_SC;
            5'b00000: decoded_op = OP_AMOADD;
            5'b00001: decoded_op = OP_AMOSWAP;
            5'b00100: decoded_op = OP_AMOXOR;
            5'b01100: decoded_op = OP_AMOAND;
            5'b01000: decoded_op = OP_AMOOR;
            5'b10000: decoded_op = OP_AMOMIN;
            5'b10100: decoded_op = OP_AMOMAX;
            5'b11000: decoded_op = OP_AMOMINU;
            5'b11100: decoded_op = OP_AMOMAXU;
            default: begin end
          endcase
        end
      end
      7'h63: begin
        case (inst_word_q[14:12])
          3'b000: decoded_op = OP_BEQ;
          3'b001: decoded_op = OP_BNE;
          3'b100: decoded_op = OP_BLT;
          3'b101: decoded_op = OP_BGE;
          3'b110: decoded_op = OP_BLTU;
          3'b111: decoded_op = OP_BGEU;
          default: begin end
        endcase
      end
      7'h6f: decoded_op = OP_JAL;
      7'h67: begin
        if (inst_word_q[14:12] == 3'b000) decoded_op = OP_JALR;
      end
      7'h0f: begin
        if (inst_word_q[14:12] == 3'b000) decoded_op = OP_FENCE;
      end
      7'h73: begin
        case (inst_word_q[14:12])
          3'b000: begin
            case (inst_word_q)
              32'h00000073: decoded_op = OP_ECALL;
              32'h00100073: decoded_op = OP_EBREAK;
              32'h10500073: decoded_op = OP_WFI;
              32'h30200073: decoded_op = OP_MRET;
              default: begin end
            endcase
          end
          3'b001: decoded_op = OP_CSRRW;
          3'b010: decoded_op = OP_CSRRS;
          3'b011: decoded_op = OP_CSRRC;
          3'b101: decoded_op = OP_CSRRWI;
          3'b110: decoded_op = OP_CSRRSI;
          3'b111: decoded_op = OP_CSRRCI;
          default: begin end
        endcase
      end
      default: begin end
    endcase

    decoded_immediate = '0;
    decoded_rs1 = 1'b0;
    decoded_rs2 = 1'b0;
    decoded_rd = 1'b0;
    case (decoded_op)
      OP_LUI, OP_AUIPC: begin
        decoded_immediate = {inst_word_q[31:12], 12'b0};
        decoded_rd = 1'b1;
      end
      OP_ADDI, OP_SLTI, OP_SLTIU, OP_XORI, OP_ORI, OP_ANDI,
      OP_SLLI, OP_SRLI, OP_SRAI,
      OP_LB, OP_LH, OP_LW, OP_LBU, OP_LHU, OP_JALR: begin
        decoded_immediate = {{20{inst_word_q[31]}}, inst_word_q[31:20]};
        decoded_rs1 = 1'b1;
        decoded_rd = 1'b1;
      end
      OP_ADD, OP_SUB, OP_SLL, OP_SLT, OP_SLTU,
      OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND,
      OP_SC, OP_AMOADD, OP_AMOSWAP, OP_AMOXOR, OP_AMOAND, OP_AMOOR,
      OP_AMOMIN, OP_AMOMAX, OP_AMOMINU, OP_AMOMAXU: begin
        decoded_rs1 = 1'b1;
        decoded_rs2 = 1'b1;
        decoded_rd = 1'b1;
      end
      OP_LR: begin
        decoded_rs1 = 1'b1;
        decoded_rd = 1'b1;
      end
      OP_SB, OP_SH, OP_SW: begin
        decoded_immediate = {{20{inst_word_q[31]}}, inst_word_q[31:25],
                             inst_word_q[11:7]};
        decoded_rs1 = 1'b1;
        decoded_rs2 = 1'b1;
      end
      OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU: begin
        decoded_immediate = {{19{inst_word_q[31]}}, inst_word_q[31],
                             inst_word_q[7], inst_word_q[30:25],
                             inst_word_q[11:8], 1'b0};
        decoded_rs1 = 1'b1;
        decoded_rs2 = 1'b1;
      end
      OP_JAL: begin
        decoded_immediate = {{11{inst_word_q[31]}}, inst_word_q[31],
                             inst_word_q[19:12], inst_word_q[20],
                             inst_word_q[30:21], 1'b0};
        decoded_rd = 1'b1;
      end
      OP_CSRRW, OP_CSRRS, OP_CSRRC: begin
        decoded_rs1 = 1'b1;
        decoded_rd = 1'b1;
      end
      OP_CSRRWI, OP_CSRRSI, OP_CSRRCI: begin
        decoded_immediate = {27'b0, inst_word_q[19:15]};
        decoded_rd = 1'b1;
      end
      default: begin end
    endcase
  end

  always_comb begin
    alu_result = '0;
    case (op_q)
      OP_LUI: alu_result = immediate_q;
      OP_AUIPC: alu_result = inst_pc_q + immediate_q;
      OP_ADDI: alu_result = rs1_data_q + immediate_q;
      OP_SLTI: alu_result = {31'b0, ($signed(rs1_data_q) < $signed(immediate_q))};
      OP_SLTIU: alu_result = {31'b0, (rs1_data_q < immediate_q)};
      OP_XORI: alu_result = rs1_data_q ^ immediate_q;
      OP_ORI: alu_result = rs1_data_q | immediate_q;
      OP_ANDI: alu_result = rs1_data_q & immediate_q;
      OP_SLLI: alu_result = rs1_data_q << immediate_q[4:0];
      OP_SRLI: alu_result = rs1_data_q >> immediate_q[4:0];
      OP_SRAI: alu_result = $signed(rs1_data_q) >>> immediate_q[4:0];
      OP_ADD: alu_result = rs1_data_q + rs2_data_q;
      OP_SUB: alu_result = rs1_data_q - rs2_data_q;
      OP_SLL: alu_result = rs1_data_q << rs2_data_q[4:0];
      OP_SLT: alu_result = {31'b0, ($signed(rs1_data_q) < $signed(rs2_data_q))};
      OP_SLTU: alu_result = {31'b0, (rs1_data_q < rs2_data_q)};
      OP_XOR: alu_result = rs1_data_q ^ rs2_data_q;
      OP_SRL: alu_result = rs1_data_q >> rs2_data_q[4:0];
      OP_SRA: alu_result = $signed(rs1_data_q) >>> rs2_data_q[4:0];
      OP_OR: alu_result = rs1_data_q | rs2_data_q;
      OP_AND: alu_result = rs1_data_q & rs2_data_q;
      OP_JAL, OP_JALR: alu_result = inst_pc_q + {29'b0, inst_bytes_q};
      default: begin end
    endcase
  end

  always_comb begin
    amo_result = '0;
    case (op_q)
      OP_AMOADD: amo_result = mem_rdata_q + rs2_data_q;
      OP_AMOSWAP: amo_result = rs2_data_q;
      OP_AMOXOR: amo_result = mem_rdata_q ^ rs2_data_q;
      OP_AMOAND: amo_result = mem_rdata_q & rs2_data_q;
      OP_AMOOR: amo_result = mem_rdata_q | rs2_data_q;
      OP_AMOMIN: amo_result = ($signed(mem_rdata_q) < $signed(rs2_data_q))
                            ? mem_rdata_q : rs2_data_q;
      OP_AMOMAX: amo_result = ($signed(mem_rdata_q) > $signed(rs2_data_q))
                            ? mem_rdata_q : rs2_data_q;
      OP_AMOMINU: amo_result = (mem_rdata_q < rs2_data_q) ? mem_rdata_q : rs2_data_q;
      OP_AMOMAXU: amo_result = (mem_rdata_q > rs2_data_q) ? mem_rdata_q : rs2_data_q;
      default: begin end
    endcase
  end

  always_comb begin
    req_valid = 1'b0;
    req = '0;
    rsp_ready = 1'b0;
    pma_valid = 1'b0;
    pma = '0;
    if (!rst) begin
      req = req_q;
      unique case (state_q)
        ST_BOUNDARY: begin
          if (!irq_eligible) begin
            pma_valid = !pc_q[0];
            pma.addr = pc_q;
            pma.size = 2'd1;
            pma.kind = PMA_FETCH;
          end
        end
        ST_FETCH_CHECK: begin
          pma_valid = 1'b1;
          pma.addr = inst_pc_q + 32'd2;
          pma.size = 2'd1;
          pma.kind = PMA_FETCH;
        end
        ST_FETCH_REQ, ST_MEMORY_REQ, ST_AMO_WRITE_REQ: req_valid = 1'b1;
        ST_FETCH_WAIT, ST_MEMORY_WAIT, ST_AMO_WRITE_WAIT: rsp_ready = 1'b1;
        ST_EXECUTE: begin
          if (is_load || is_store || is_atomic) begin
            pma_valid = mem_aligned;
            pma.addr = effective_addr;
            pma.size = mem_size;
            pma.kind = mem_kind;
          end
        end
        ST_DECODE, ST_AMO_EXECUTE, ST_COMMIT, ST_TRAP: begin end
      endcase
    end
  end

  always_comb begin
    event_trace = '0;
    if ((state_q == ST_COMMIT) || (state_q == ST_TRAP)) begin
      event_trace.order = order_q;
      event_trace.pc_before = inst_pc_q;
      event_trace.insn_valid = inst_valid_q;
      event_trace.insn = inst_valid_q ? inst_raw_q : 32'b0;
      event_trace.rs1_addr = rs1_addr_q;
      event_trace.rs2_addr = rs2_addr_q;
      event_trace.rs1_data = rs1_data_q;
      event_trace.rs2_data = rs2_data_q;
      // Same-edge snapshots for CSR writes, MRET and trap entry all use the bank's combinational next state.
      event_trace.mstatus = post_mstatus;
      event_trace.mepc = post_mepc;
      event_trace.mcause = post_mcause;
      event_trace.mtval = post_mtval;
      if (is_load || is_store || is_atomic) begin
        event_trace.mem_valid = 1'b1;
        event_trace.mem_kind = mem_kind;
        event_trace.mem_addr = mem_addr_q;
      end
      if (state_q == ST_COMMIT) begin
        event_trace.kind = EVENT_RETIRE;
        event_trace.pc_after = next_pc_q;
        if (rd_addr_q != 5'd0) begin
          event_trace.rd_write = 1'b1;
          event_trace.rd_addr = rd_addr_q;
          event_trace.rd_data = commit_wb;
        end
        if (is_csr) begin
          event_trace.csr_valid = 1'b1;
          event_trace.csr_addr = csr_addr;
          event_trace.csr_read = csr_read;
          event_trace.csr_write = csr_write;
          event_trace.csr_rdata = csr_read ? csr_rdata : 32'b0;
          event_trace.csr_wdata = csr_write ? csr_wvalue : 32'b0;
        end
        if (is_load || is_lr || is_amo) begin
          event_trace.mem_rmask = mem_mask;
          event_trace.mem_rdata = mem_rdata_q;
        end
        if (is_store || is_amo || (is_sc && (result_q == 32'b0))) begin
          event_trace.mem_wmask = req_q.wstrb;
          event_trace.mem_wdata = req_q.wdata;
        end
      end else begin
        event_trace.kind = trap_interrupt_q ? EVENT_INTERRUPT : EVENT_EXCEPTION;
        event_trace.pc_after = csr_mtvec;
        event_trace.trap_cause = trap_cause_q;
        event_trace.trap_tval = trap_tval_q;
      end
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      state_q <= ST_BOUNDARY;
      op_q <= OP_ILLEGAL;
      for (int unsigned i = 0; i < 32; i++) begin
        gpr_q[i] <= '0;
      end
      pc_q <= RESET_PC;
      inst_pc_q <= '0;
      inst_word_q <= '0;
      inst_raw_q <= '0;
      inst_bytes_q <= 3'd2;
      fetch_second_q <= 1'b0;
      inst_valid_q <= 1'b0;
      rs1_addr_q <= '0;
      rs2_addr_q <= '0;
      rd_addr_q <= '0;
      rs1_data_q <= '0;
      rs2_data_q <= '0;
      immediate_q <= '0;
      result_q <= '0;
      next_pc_q <= '0;
      mem_addr_q <= '0;
      mem_rdata_q <= '0;
      reservation_valid_q <= 1'b0;
      reservation_addr_q <= '0;
      trap_cause_q <= '0;
      trap_tval_q <= '0;
      trap_interrupt_q <= 1'b0;
      order_q <= '0;
      event_valid_q <= 1'b0;
      trace_q <= '0;
      req_q <= '0;
    end else begin
      event_valid_q <= 1'b0;
      trace_q <= '0;
      unique case (state_q)
        ST_BOUNDARY: begin
          inst_pc_q <= pc_q;
          inst_word_q <= '0;
          inst_raw_q <= '0;
          inst_bytes_q <= 3'd2;
          fetch_second_q <= 1'b0;
          inst_valid_q <= 1'b0;
          op_q <= OP_ILLEGAL;
          rs1_addr_q <= '0;
          rs2_addr_q <= '0;
          rd_addr_q <= '0;
          rs1_data_q <= '0;
          rs2_data_q <= '0;
          immediate_q <= '0;
          result_q <= '0;
          next_pc_q <= pc_q;
          mem_addr_q <= '0;
          mem_rdata_q <= '0;
          trap_cause_q <= '0;
          trap_tval_q <= '0;
          trap_interrupt_q <= 1'b0;
          // Accept interrupts only at the boundary, before fetch or PMA checks, saving the next PC to execute.
          if (irq_eligible) begin
            trap_interrupt_q <= 1'b1;
            trap_cause_q <= irq_cause;
            state_q <= ST_TRAP;
          end else if (pc_q[0]) begin
            trap_cause_q <= 32'd0;
            trap_tval_q <= pc_q;
            state_q <= ST_TRAP;
          end else if (!pma_allow) begin
            trap_cause_q <= 32'd1;
            trap_tval_q <= pc_q;
            state_q <= ST_TRAP;
          end else begin
            req_q <= '{addr: pc_q, wdata: 32'b0, wstrb: 4'b0,
                       size: 2'd1, write: 1'b0, instr: 1'b1};
            state_q <= ST_FETCH_REQ;
          end
        end
        ST_FETCH_CHECK: begin
          if (!pma_allow) begin
            trap_cause_q <= 32'd1;
            trap_tval_q <= inst_pc_q + 32'd2;
            state_q <= ST_TRAP;
          end else begin
            req_q <= '{addr: inst_pc_q + 32'd2, wdata: 32'b0, wstrb: 4'b0,
                       size: 2'd1, write: 1'b0, instr: 1'b1};
            state_q <= ST_FETCH_REQ;
          end
        end
        ST_FETCH_REQ: begin
          if (req_fire) state_q <= ST_FETCH_WAIT;
        end
        ST_FETCH_WAIT: begin
          if (rsp_fire) begin
            if (rsp.error) begin
              trap_cause_q <= 32'd1;
              trap_tval_q <= req_q.addr;
              state_q <= ST_TRAP;
            end else if (fetch_second_q) begin
              inst_word_q <= {fetch_halfword, inst_raw_q[15:0]};
              inst_raw_q <= {fetch_halfword, inst_raw_q[15:0]};
              inst_valid_q <= 1'b1;
              state_q <= ST_DECODE;
            end else if (fetch_halfword[1:0] != 2'b11) begin
              inst_word_q <= compressed_illegal ? 32'b0 : compressed_word;
              inst_raw_q <= {16'b0, fetch_halfword};
              inst_bytes_q <= 3'd2;
              inst_valid_q <= 1'b1;
              state_q <= ST_DECODE;
            end else if (fetch_halfword[4:2] == 3'b111) begin
              inst_word_q <= 32'b0;
              inst_raw_q <= {16'b0, fetch_halfword};
              inst_bytes_q <= 3'd2;
              inst_valid_q <= 1'b1;
              state_q <= ST_DECODE;
            end else begin
              inst_raw_q <= {16'b0, fetch_halfword};
              inst_bytes_q <= 3'd4;
              fetch_second_q <= 1'b1;
              state_q <= ST_FETCH_CHECK;
            end
          end
        end
        ST_DECODE: begin
          op_q <= decoded_op;
          immediate_q <= decoded_immediate;
          rs1_addr_q <= decoded_rs1 ? inst_word_q[19:15] : 5'b0;
          rs2_addr_q <= decoded_rs2 ? inst_word_q[24:20] : 5'b0;
          rs1_data_q <= decoded_rs1 ? gpr_q[inst_word_q[19:15]] : 32'b0;
          rs2_data_q <= decoded_rs2 ? gpr_q[inst_word_q[24:20]] : 32'b0;
          rd_addr_q <= decoded_rd ? inst_word_q[11:7] : 5'b0;
          if (decoded_op == OP_ILLEGAL) begin
            trap_cause_q <= 32'd2;
            trap_tval_q <= '0;
            state_q <= ST_TRAP;
          end else begin
            state_q <= ST_EXECUTE;
          end
        end
        ST_EXECUTE: begin
          next_pc_q <= inst_pc_q + {29'b0, inst_bytes_q};
          result_q <= alu_result;
          case (op_q)
            OP_LUI, OP_AUIPC, OP_ADDI, OP_SLTI, OP_SLTIU, OP_XORI, OP_ORI, OP_ANDI,
            OP_SLLI, OP_SRLI, OP_SRAI, OP_ADD, OP_SUB, OP_SLL, OP_SLT, OP_SLTU,
            OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND,
            OP_FENCE, OP_WFI: state_q <= ST_COMMIT;
            OP_CSRRW, OP_CSRRS, OP_CSRRC, OP_CSRRWI, OP_CSRRSI, OP_CSRRCI: begin
              if (!csr_legal) begin
                trap_cause_q <= 32'd2;
                trap_tval_q <= '0;
                state_q <= ST_TRAP;
              end else begin
                state_q <= ST_COMMIT;
              end
            end
            OP_MRET: begin
              next_pc_q <= csr_mepc;
              state_q <= ST_COMMIT;
            end
            OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU: begin
              if (branch_taken && (control_target[0])) begin
                trap_cause_q <= 32'd0;
                trap_tval_q <= control_target;
                state_q <= ST_TRAP;
              end else begin
                if (branch_taken) next_pc_q <= control_target;
                state_q <= ST_COMMIT;
              end
            end
            OP_JAL, OP_JALR: begin
              if (control_target[0]) begin
                trap_cause_q <= 32'd0;
                trap_tval_q <= control_target;
                state_q <= ST_TRAP;
              end else begin
                next_pc_q <= control_target;
                state_q <= ST_COMMIT;
              end
            end
            OP_LB, OP_LH, OP_LW, OP_LBU, OP_LHU, OP_SB, OP_SH, OP_SW,
            OP_LR, OP_SC, OP_AMOADD, OP_AMOSWAP, OP_AMOXOR, OP_AMOAND, OP_AMOOR,
            OP_AMOMIN, OP_AMOMAX, OP_AMOMINU, OP_AMOMAXU: begin
              mem_addr_q <= effective_addr;
              if (!mem_aligned) begin
                trap_cause_q <= (is_load || is_lr) ? 32'd4 : 32'd6;
                trap_tval_q <= effective_addr;
                state_q <= ST_TRAP;
              end else if (!pma_allow) begin
                trap_cause_q <= (is_load || is_lr) ? 32'd5 : 32'd7;
                trap_tval_q <= effective_addr;
                state_q <= ST_TRAP;
              end else begin
                if (is_sc) reservation_valid_q <= 1'b0;
                if (is_sc && (!reservation_valid_q
                              || (reservation_addr_q != effective_addr[31:2]))) begin
                  result_q <= 32'd1;
                  state_q <= ST_COMMIT;
                end else begin
                  req_q <= '{addr: effective_addr,
                             wdata: ((is_store || is_sc)
                                     ? (rs2_data_q << {effective_addr[1:0], 3'b000}) : 32'b0),
                             wstrb: ((is_store || is_sc) ? mem_mask : 4'h0),
                             size: mem_size, write: (is_store || is_sc), instr: 1'b0};
                  state_q <= ST_MEMORY_REQ;
                end
              end
            end
            OP_ECALL: begin
              trap_cause_q <= 32'd11;
              trap_tval_q <= '0;
              state_q <= ST_TRAP;
            end
            OP_EBREAK: begin
              trap_cause_q <= 32'd3;
              trap_tval_q <= '0;
              state_q <= ST_TRAP;
            end
            default: begin
              trap_cause_q <= 32'd2;
              trap_tval_q <= '0;
              state_q <= ST_TRAP;
            end
          endcase
        end
        ST_MEMORY_REQ: begin
          if (req_fire) state_q <= ST_MEMORY_WAIT;
        end
        ST_MEMORY_WAIT: begin
          if (rsp_fire) begin
            if (rsp.error) begin
              trap_cause_q <= (is_load || is_lr) ? 32'd5 : 32'd7;
              trap_tval_q <= mem_addr_q;
              state_q <= ST_TRAP;
            end else if (is_amo) begin
              mem_rdata_q <= rsp.rdata;
              state_q <= ST_AMO_EXECUTE;
            end else begin
              if (is_load || is_lr) begin
                result_q <= load_result;
                mem_rdata_q <= rsp.rdata;
              end
              if (is_store && reservation_valid_q
                  && (reservation_addr_q == mem_addr_q[31:2])) begin
                reservation_valid_q <= 1'b0;
              end
              if (is_sc) result_q <= 32'b0;
              state_q <= ST_COMMIT;
            end
          end
        end
        ST_AMO_EXECUTE: begin
          req_q <= '{addr: mem_addr_q, wdata: amo_result, wstrb: 4'hf,
                     size: 2'd2, write: 1'b1, instr: 1'b0};
          state_q <= ST_AMO_WRITE_REQ;
        end
        ST_AMO_WRITE_REQ: begin
          if (req_fire) state_q <= ST_AMO_WRITE_WAIT;
        end
        ST_AMO_WRITE_WAIT: begin
          if (rsp_fire) begin
            if (rsp.error) begin
              trap_cause_q <= 32'd7;
              trap_tval_q <= mem_addr_q;
              state_q <= ST_TRAP;
            end else begin
              if (is_amo && reservation_valid_q
                  && (reservation_addr_q == mem_addr_q[31:2])) begin
                reservation_valid_q <= 1'b0;
              end
              result_q <= mem_rdata_q;
              state_q <= ST_COMMIT;
            end
          end
        end
        ST_COMMIT: begin
          if (is_lr) begin
            reservation_valid_q <= 1'b1;
            reservation_addr_q <= mem_addr_q[31:2];
          end else if (mret) begin
            reservation_valid_q <= 1'b0;
          end
          if (rd_addr_q != 5'd0) gpr_q[rd_addr_q] <= commit_wb;
          pc_q <= next_pc_q;
          trace_q <= event_trace;
          event_valid_q <= 1'b1;
          order_q <= order_q + 64'd1;
          state_q <= ST_BOUNDARY;
        end
        ST_TRAP: begin
          reservation_valid_q <= 1'b0;
          pc_q <= csr_mtvec;
          trace_q <= event_trace;
          event_valid_q <= 1'b1;
          order_q <= order_q + 64'd1;
          state_q <= ST_BOUNDARY;
        end
      endcase
    end
  end

`ifndef SYNTHESIS
  localparam logic [32:0] RAM_LIMIT = 33'(RAM_BASE) + 33'(RAM_BYTES);
  logic sim_outstanding_q;
  logic sim_instruction_pending_q;
  logic sim_stalled_q;
  logic sim_store_completed_q;
  logic sim_reserved_write_completed_q;
  logic sim_illegal_csr_q;
  logic sim_response_error_q;
  logic sim_memory_preflight_q;
  logic sim_memory_read_completed_q;
  logic sim_atomic_response_error_q;
  logic [31:0] sim_atomic_error_cause_q;
  logic sim_amo_active_q, sim_amo_read_completed_q, sim_amo_write_completed_q;
  logic sim_sc_evaluated_q, sim_sc_match_q;
  mem_req_t sim_previous_req_q;
  state_t sim_previous_state_q;

  initial begin
    assert (RAM_BASE[1:0] == 2'b00)
      else $fatal(1, "RAM_BASE must be word-aligned");
    assert ((RAM_BYTES >= 32'h400) && (RAM_BYTES[1:0] == 2'b00))
      else $fatal(1, "RAM_BYTES must be word-aligned and at least 0x400");
    assert (RAM_LIMIT <= 33'h100000000)
      else $fatal(1, "RAM must not wrap the address space");
    assert (!RESET_PC[0] && (RESET_PC >= RAM_BASE)
            && ((33'(RESET_PC) + 33'd2) <= RAM_LIMIT))
      else $fatal(1, "RESET_PC must address a complete aligned RAM halfword");
    assert ((MTVEC_RESET[1:0] == 2'b00) && (MTVEC_RESET >= RAM_BASE)
            && ((33'(MTVEC_RESET) + 33'd4) <= RAM_LIMIT))
      else $fatal(1, "MTVEC_RESET must address a complete aligned RAM word");
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      sim_outstanding_q <= 1'b0;
      sim_instruction_pending_q <= 1'b0;
      sim_stalled_q <= 1'b0;
      sim_store_completed_q <= 1'b0;
      sim_reserved_write_completed_q <= 1'b0;
      sim_illegal_csr_q <= 1'b0;
      sim_response_error_q <= 1'b0;
      sim_memory_preflight_q <= 1'b0;
      sim_memory_read_completed_q <= 1'b0;
      sim_atomic_response_error_q <= 1'b0;
      sim_atomic_error_cause_q <= '0;
      sim_amo_active_q <= 1'b0;
      sim_amo_read_completed_q <= 1'b0;
      sim_amo_write_completed_q <= 1'b0;
      sim_sc_evaluated_q <= 1'b0;
      sim_sc_match_q <= 1'b0;
      sim_previous_req_q <= '0;
      sim_previous_state_q <= ST_BOUNDARY;
      assert (!req_valid && !rsp_ready && !pma_valid && !event_valid
              && !csr_valid && !csr_write && !retire && !trap_enter && !mret)
        else $fatal(1, "Core activity during reset");
    end else begin
      sim_stalled_q <= req_valid && !req_ready;
      sim_store_completed_q <= rsp_fire && !rsp.error
                            && (((state_q == ST_MEMORY_WAIT) && (is_store || is_sc))
                                || ((state_q == ST_AMO_WRITE_WAIT) && is_amo));
      sim_reserved_write_completed_q <= rsp_fire && !rsp.error && reservation_valid_q
                                     && (reservation_addr_q == mem_addr_q[31:2])
                                     && (((state_q == ST_MEMORY_WAIT) && is_store)
                                         || ((state_q == ST_AMO_WRITE_WAIT) && is_amo));
      sim_illegal_csr_q <= (state_q == ST_EXECUTE) && csr_valid && !csr_legal;
      sim_response_error_q <= rsp_fire && rsp.error;
      sim_memory_read_completed_q <= (state_q == ST_MEMORY_WAIT)
                                  && rsp_fire && !rsp.error && (is_load || is_lr || is_amo);
      sim_atomic_response_error_q <= rsp_fire && rsp.error && is_atomic;
      sim_atomic_error_cause_q <= is_lr ? 32'd5 : 32'd7;
      sim_sc_evaluated_q <= (state_q == ST_EXECUTE) && is_sc && mem_aligned && pma_allow;
      sim_previous_req_q <= req;
      sim_previous_state_q <= state_q;
      if (state_q == ST_BOUNDARY) begin
        sim_memory_preflight_q <= 1'b0;
        sim_amo_read_completed_q <= 1'b0;
        sim_amo_write_completed_q <= 1'b0;
        sim_sc_match_q <= 1'b0;
      end
      if ((state_q == ST_EXECUTE) && (is_load || is_store || is_atomic)) begin
        sim_memory_preflight_q <= mem_aligned && pma_allow;
        if (is_sc) begin
          sim_sc_match_q <= reservation_valid_q
                         && (reservation_addr_q == effective_addr[31:2]);
        end
        if (is_amo && mem_aligned && pma_allow) sim_amo_active_q <= 1'b1;
      end
      if ((state_q == ST_MEMORY_WAIT) && rsp_fire && !rsp.error && is_amo) begin
        sim_amo_read_completed_q <= 1'b1;
      end
      if ((state_q == ST_AMO_WRITE_WAIT) && rsp_fire && !rsp.error) begin
        sim_amo_write_completed_q <= 1'b1;
      end
      if ((state_q == ST_COMMIT) || (state_q == ST_TRAP)) sim_amo_active_q <= 1'b0;
      if (sim_stalled_q) begin
        assert (req_valid && (req == sim_previous_req_q))
          else $fatal(1, "Stalled request changed");
      end
      if (sim_store_completed_q) begin
        assert (state_q == ST_COMMIT)
          else $fatal(1, "Successful store did not proceed directly to COMMIT");
      end
      if (sim_reserved_write_completed_q) begin
        assert (!reservation_valid_q)
          else $fatal(1, "Overlapping write must clear the reservation at its successful response edge");
      end
      if (sim_response_error_q) begin
        assert (trap_enter && !trap_interrupt_q && !retire)
          else $fatal(1, "A bus response error must enter a synchronous exception, without retirement or replacement by an interrupt");
      end
      if (sim_atomic_response_error_q) begin
        assert (trap_enter && !trap_interrupt_q && !retire
                && (trap_cause_q == sim_atomic_error_cause_q)
                && (trap_tval_q == mem_addr_q) && !req_valid
                && !event_trace.rd_write && (event_trace.rd_addr == 5'b0)
                && (event_trace.rd_data == 32'b0)
                && (event_trace.mem_rmask == 4'b0) && (event_trace.mem_wmask == 4'b0)
                && (event_trace.mem_rdata == 32'b0) && (event_trace.mem_wdata == 32'b0))
          else $fatal(1, "Atomic response error must trap precisely without memory results");
      end
      if (sim_sc_evaluated_q) begin
        assert (!reservation_valid_q
                && (sim_sc_match_q
                    ? ((state_q == ST_MEMORY_REQ) && req_valid && req.write
                       && (req.wstrb == 4'hf) && (req.wdata == rs2_data_q))
                    : ((state_q == ST_COMMIT) && !req_valid && (result_q == 32'd1))))
          else $fatal(1, "SC must consume its reservation and use the pre-clear match");
      end
      if (sim_amo_active_q) begin
        assert (is_amo && sim_instruction_pending_q && !trap_interrupt_q
                && (!req_valid || !req.instr)
                && ((state_q == ST_MEMORY_REQ) || (state_q == ST_MEMORY_WAIT)
                    || (state_q == ST_AMO_EXECUTE) || (state_q == ST_AMO_WRITE_REQ)
                    || (state_q == ST_AMO_WRITE_WAIT) || (state_q == ST_COMMIT)
                    || (state_q == ST_TRAP)))
          else $fatal(1, "AMO sequence must not interleave fetches, other instructions or IRQs");
      end
      if (is_amo && ((state_q == ST_MEMORY_REQ) || (state_q == ST_MEMORY_WAIT))) begin
        assert (sim_amo_active_q && !sim_amo_read_completed_q
                && !sim_amo_write_completed_q && !req_q.write && (req_q.wstrb == 4'b0))
          else $fatal(1, "AMO must perform exactly one read before its write phase");
      end
      if ((state_q == ST_AMO_EXECUTE) || (state_q == ST_AMO_WRITE_REQ)
          || (state_q == ST_AMO_WRITE_WAIT)) begin
        assert (is_amo && sim_amo_active_q && sim_amo_read_completed_q
                && !sim_amo_write_completed_q && !trap_interrupt_q)
          else $fatal(1, "AMO compute/write requires a successful read and no interrupt entry");
        if (state_q == ST_AMO_EXECUTE) begin
          assert (sim_memory_read_completed_q && (sim_previous_state_q == ST_MEMORY_WAIT))
            else $fatal(1, "AMO compute must immediately follow its successful read");
        end else begin
          assert (req_q.write && !req_q.instr && (req_q.addr == mem_addr_q)
                  && (req_q.size == 2'd2) && (req_q.wstrb == 4'hf)
                  && (req_q.wdata == amo_result))
            else $fatal(1, "AMO write must use the saved address, old word and source operand");
        end
      end
      if (sim_illegal_csr_q) begin
        assert (trap_enter && !trap_interrupt_q && !retire && !mret
                && !csr_valid && !csr_write
                && (trap_cause_q == 32'd2) && (trap_tval_q == 32'b0))
          else $fatal(1, "An illegal CSR access must enter an exception without explicit writes");
      end
      if (sim_previous_state_q == ST_COMMIT) begin
        assert (event_valid && (trace_q.kind == EVENT_RETIRE))
          else $fatal(1, "COMMIT did not emit a retirement event");
        if (trace_q.rd_write) begin
          assert (gpr_q[trace_q.rd_addr] == trace_q.rd_data)
            else $fatal(1, "Retirement trace disagrees with the actual GPR writeback value");
        end
      end
      if (sim_previous_state_q == ST_TRAP) begin
        assert (event_valid
                && (trace_q.kind == (trap_interrupt_q ? EVENT_INTERRUPT : EVENT_EXCEPTION))
                && !trace_q.rd_write && (trace_q.rd_addr == 5'b0) && (trace_q.rd_data == 32'b0)
                && (trace_q.mem_rmask == 4'b0) && (trace_q.mem_wmask == 4'b0)
                && (trace_q.mem_rdata == 32'b0) && (trace_q.mem_wdata == 32'b0)
                && !trace_q.csr_valid && (trace_q.csr_addr == 12'b0)
                && !trace_q.csr_read && !trace_q.csr_write
                && (trace_q.csr_rdata == 32'b0) && (trace_q.csr_wdata == 32'b0))
          else $fatal(1, "Incorrect TRAP event kind or side effects; synchronous exceptions must not retire");
      end
      if (event_valid && (trace_q.kind == EVENT_INTERRUPT)) begin
        assert ((sim_previous_state_q == ST_TRAP)
                && !trace_q.insn_valid && (trace_q.insn == 32'b0)
                && (trace_q.rs1_addr == 5'b0) && (trace_q.rs2_addr == 5'b0)
                && (trace_q.rs1_data == 32'b0) && (trace_q.rs2_data == 32'b0)
                && !trace_q.rd_write && (trace_q.rd_addr == 5'b0) && (trace_q.rd_data == 32'b0)
                && !trace_q.mem_valid && (trace_q.mem_kind == 3'b0)
                && (trace_q.mem_addr == 32'b0)
                && (trace_q.mem_rmask == 4'b0) && (trace_q.mem_wmask == 4'b0)
                && (trace_q.mem_rdata == 32'b0) && (trace_q.mem_wdata == 32'b0)
                && !trace_q.csr_valid && (trace_q.csr_addr == 12'b0)
                && !trace_q.csr_read && !trace_q.csr_write
                && (trace_q.csr_rdata == 32'b0) && (trace_q.csr_wdata == 32'b0))
          else $fatal(1, "Interrupt events must not carry instruction, register, memory access or explicit CSR fields");
        assert ((trace_q.trap_cause == 32'h8000000b)
                || (trace_q.trap_cause == 32'h80000003)
                || (trace_q.trap_cause == 32'h80000007))
          else $fatal(1, "Interrupt cause must be MEI, MSI or MTI");
        assert ((trace_q.trap_tval == 32'b0) && (trace_q.mtval == 32'b0)
                && (trace_q.mepc == trace_q.pc_before) && (trace_q.mcause == trace_q.trap_cause))
          else $fatal(1, "Interrupt entry must save the resume PC, latch the cause and clear mtval");
      end
      if ((sim_previous_state_q == ST_COMMIT) || (sim_previous_state_q == ST_TRAP)) begin
        assert ((trace_q.mstatus == post_mstatus) && (trace_q.mepc == post_mepc)
                && (trace_q.mcause == post_mcause) && (trace_q.mtval == post_mtval))
          else $fatal(1, "Event snapshot disagrees with the bank's post-edge state");
      end
      assert (gpr_q[0] == 32'b0)
        else $fatal(1, "x0 changed");
      assert (!pc_q[0] && !csr_mepc[0] && (csr_mtvec[1:0] == 2'b00))
        else $fatal(1, "PC/mepc is not halfword-aligned or mtvec is not word-aligned");
      assert (!rsp_valid || sim_outstanding_q)
        else $fatal(1, "Response without an outstanding request");
      assert (!req_valid || !sim_outstanding_q)
        else $fatal(1, "New request while a transaction is outstanding");
      assert (sim_outstanding_q == ((state_q == ST_FETCH_WAIT)
                                   || (state_q == ST_MEMORY_WAIT)
                                   || (state_q == ST_AMO_WRITE_WAIT)))
        else $fatal(1, "Outstanding transaction disagrees with wait state");
      assert (!(req_fire && rsp_fire))
        else $fatal(1, "Request and response accepted on the same edge");
      assert (!(req_valid && req.instr && sim_instruction_pending_q)
              || (fetch_second_q && !inst_valid_q && (req.addr == inst_pc_q + 32'd2)))
        else $fatal(1, "Fetch is not the pending instruction's second halfword");
      assert (!req_valid || (req.size == 2'd0)
              || ((req.size == 2'd1) && (req.addr[0] == 1'b0))
              || ((req.size == 2'd2) && (req.addr[1:0] == 2'b00)))
        else $fatal(1, "Invalid size or misaligned bus request");
      if (req_valid && req.instr) begin
        assert ((req.size == 2'd1) && !req.write && (req.wstrb == 4'b0))
          else $fatal(1, "Instruction fetch is not a halfword read");
      end
      if (req_valid && !req.instr) begin
        assert (sim_instruction_pending_q && inst_valid_q && sim_memory_preflight_q
                && (is_load || is_store || is_atomic))
          else $fatal(1, "Data request without a legal preflighted pending memory instruction");
        if (is_atomic) begin
          assert ((req.addr == mem_addr_q) && (req.size == 2'd2)
                  && (req.write == (is_sc || (is_amo && (state_q == ST_AMO_WRITE_REQ))))
                  && (req.wstrb == (req.write ? 4'hf : 4'b0)))
            else $fatal(1, "Atomic request has an invalid address, width or phase");
        end
      end
      if (req_fire) begin
        sim_outstanding_q <= 1'b1;
        if (req.instr) sim_instruction_pending_q <= 1'b1;
      end
      if (rsp_fire) sim_outstanding_q <= 1'b0;
      if ((state_q == ST_COMMIT) || (state_q == ST_TRAP)) begin
        assert (!sim_outstanding_q)
          else $fatal(1, "Architectural event with an outstanding transaction");
        sim_instruction_pending_q <= 1'b0;
      end
      if ((state_q == ST_BOUNDARY) && irq_eligible) begin
        assert (!req_valid && !pma_valid)
          else $fatal(1, "A boundary interrupt must precede the next fetch and PMA check");
      end
      if (state_q == ST_TRAP) begin
        assert (!retire && !mret && !csr_valid && !csr_write)
          else $fatal(1, "Trap entry must not retire or perform explicit CSR writes");
        if (trap_interrupt_q) begin
          assert ((sim_previous_state_q == ST_BOUNDARY) && !sim_instruction_pending_q)
            else $fatal(1, "Interrupts may enter only at a boundary with no in-flight instruction, never interrupting a bus wait");
        end
      end
      if (csr_valid) begin
        assert (inst_valid_q && !req_valid && !rsp_ready && !pma_valid && !trap_enter)
          else $fatal(1, "CSR access coincides with illegal bus or exception activity");
        if (is_csr_imm) begin
          assert ((rs1_addr_q == 5'b0) && (rs2_addr_q == 5'b0)
                  && (rs1_data_q == 32'b0) && (rs2_data_q == 32'b0))
            else $fatal(1, "Immediate CSR instructions must not report GPR source operands");
        end
        if ((op_q == OP_CSRRW) || (op_q == OP_CSRRWI)) begin
          assert (csr_write && (csr_read == (rd_addr_q != 5'd0)))
            else $fatal(1, "CSRRW read/write intent disagrees with the encoding");
        end else begin
          assert (csr_read && (csr_write == (inst_word_q[19:15] != 5'd0)))
            else $fatal(1, "CSRRS/CSRRC write suppression must depend only on the source encoding");
        end
      end
      if (state_q == ST_COMMIT) begin
        assert (inst_valid_q && (op_q != OP_ILLEGAL)
                && (op_q != OP_ECALL) && (op_q != OP_EBREAK))
          else $fatal(1, "Faulting or absent instruction reached COMMIT");
        if (is_atomic) begin
          assert (sim_memory_preflight_q && event_trace.mem_valid
                  && (event_trace.mem_kind == mem_kind) && (event_trace.mem_addr == mem_addr_q)
                  && !trap_interrupt_q && !event_trace.csr_valid
                  && (event_trace.rd_write == (rd_addr_q != 5'b0))
                  && ((rd_addr_q != 5'b0)
                      || ((event_trace.rd_addr == 5'b0) && (event_trace.rd_data == 32'b0))))
            else $fatal(1, "Atomic retirement must be preflighted and report only committed results");
          if (is_lr) begin
            assert (sim_memory_read_completed_q && (result_q == mem_rdata_q)
                    && (rs2_addr_q == 5'b0) && (rs2_data_q == 32'b0)
                    && (event_trace.mem_rmask == 4'hf)
                    && (event_trace.mem_rdata == mem_rdata_q)
                    && (event_trace.mem_wmask == 4'b0) && (event_trace.mem_wdata == 32'b0))
              else $fatal(1, "LR retirement requires one successful word read and no rs2");
          end else if (is_sc) begin
            assert (!reservation_valid_q
                    && (event_trace.mem_rmask == 4'b0) && (event_trace.mem_rdata == 32'b0)
                    && (sim_sc_match_q
                        ? (sim_store_completed_q && (result_q == 32'b0)
                           && (event_trace.mem_wmask == 4'hf)
                           && (event_trace.mem_wdata == rs2_data_q))
                        : ((result_q == 32'd1) && (event_trace.mem_wmask == 4'b0)
                           && (event_trace.mem_wdata == 32'b0))))
              else $fatal(1, "SC retirement must distinguish a successful write from reservation failure");
          end else begin
            assert (sim_amo_read_completed_q && sim_amo_write_completed_q
                    && sim_store_completed_q && (result_q == mem_rdata_q)
                    && (event_trace.mem_rmask == 4'hf) && (event_trace.mem_wmask == 4'hf)
                    && (event_trace.mem_rdata == mem_rdata_q)
                    && (event_trace.mem_wdata == amo_result))
              else $fatal(1, "AMO retirement requires both successful phases and the original word result");
          end
        end
        if (is_csr) begin
          assert (csr_valid && csr_legal && event_trace.csr_valid
                  && !event_trace.mem_valid
                  && (!event_trace.rd_write || (event_trace.rd_data == csr_rdata))
                  && (csr_read || (event_trace.csr_rdata == 32'b0))
                  && (csr_write || (event_trace.csr_wdata == 32'b0)))
            else $fatal(1, "Illegal CSR retirement or inconsistent CSR trace side effects");
        end
        if (op_q == OP_MRET) begin
          assert (mret && !csr_valid && !event_trace.csr_valid && !event_trace.rd_write
                  && (next_pc_q == csr_mepc))
            else $fatal(1, "Incorrect MRET target or retirement side effects");
        end
      end
    end
  end
`endif
endmodule
