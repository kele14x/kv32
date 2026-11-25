// No misa or other ISA advertisement is implemented.
module kv32_core (
  input  logic clk,
  input  logic rst,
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
    ST_MEMORY_REQ, ST_MEMORY_WAIT, ST_COMMIT, ST_TRAP
  } state_t;

  typedef enum logic [5:0] {
    OP_ILLEGAL, OP_LUI, OP_AUIPC,
    OP_ADDI, OP_SLTI, OP_SLTIU, OP_XORI, OP_ORI, OP_ANDI,
    OP_SLLI, OP_SRLI, OP_SRAI,
    OP_ADD, OP_SUB, OP_SLL, OP_SLT, OP_SLTU,
    OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND,
    OP_LB, OP_LH, OP_LW, OP_LBU, OP_LHU, OP_SB, OP_SH, OP_SW,
    OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU,
    OP_JAL, OP_JALR, OP_FENCE, OP_ECALL, OP_EBREAK, OP_WFI
  } op_t;

  state_t state_q;
  op_t op_q, decoded_op;
  logic [31:0] gpr_q [0:31];
  logic [31:0] pc_q, inst_pc_q, inst_word_q;
  logic inst_valid_q;
  logic [4:0] rs1_addr_q, rs2_addr_q, rd_addr_q;
  logic [31:0] rs1_data_q, rs2_data_q;
  logic [31:0] immediate_q, decoded_immediate;
  logic decoded_rs1, decoded_rs2, decoded_rd;
  logic [31:0] result_q, next_pc_q, mem_addr_q, mem_rdata_q;
  logic [31:0] trap_cause_q, trap_tval_q;
  logic [31:0] mstatus_q, mepc_q, mcause_q, mtval_q;
  logic [31:0] trap_mstatus;
  logic [63:0] order_q;
  logic event_valid_q;
  mem_req_t req_q;
  trace_t trace_q, event_trace;
  logic req_fire, rsp_fire;
  logic [31:0] effective_addr, control_target, alu_result;
  logic [31:0] shifted_rdata, load_result;
  logic branch_taken, is_load, is_store, mem_aligned;
  logic [1:0] mem_size;
  logic [3:0] mem_mask;

  assign req_fire = req_valid && req_ready;
  assign rsp_fire = rsp_valid && rsp_ready;
  assign event_valid = !rst && event_valid_q;
  assign trace = trace_q;
  assign effective_addr = rs1_data_q + immediate_q;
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
  assign shifted_rdata = rsp.rdata >> {mem_addr_q[1:0], 3'b000};
  assign trap_mstatus = 32'h00001800 | ((mstatus_q & 32'h00000008) << 4);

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
        case (inst_word_q)
          32'h00000073: decoded_op = OP_ECALL;
          32'h00100073: decoded_op = OP_EBREAK;
          32'h10500073: decoded_op = OP_WFI;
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
      OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND: begin
        decoded_rs1 = 1'b1;
        decoded_rs2 = 1'b1;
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
      OP_JAL, OP_JALR: alu_result = inst_pc_q + 32'd4;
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
          pma_valid = (pc_q[1:0] == 2'b00);
          pma.addr = pc_q;
          pma.size = 2'd2;
          pma.kind = PMA_FETCH;
        end
        ST_FETCH_REQ, ST_MEMORY_REQ: req_valid = 1'b1;
        ST_FETCH_WAIT, ST_MEMORY_WAIT: rsp_ready = 1'b1;
        ST_EXECUTE: begin
          if (is_load || is_store) begin
            pma_valid = mem_aligned;
            pma.addr = effective_addr;
            pma.size = mem_size;
            pma.kind = is_load ? PMA_LOAD : PMA_STORE;
          end
        end
        ST_DECODE, ST_COMMIT, ST_TRAP: begin end
      endcase
    end
  end

  always_comb begin
    event_trace = '0;
    if ((state_q == ST_COMMIT) || (state_q == ST_TRAP)) begin
      event_trace.order = order_q;
      event_trace.pc_before = inst_pc_q;
      event_trace.insn_valid = inst_valid_q;
      event_trace.insn = inst_valid_q ? inst_word_q : 32'b0;
      event_trace.rs1_addr = rs1_addr_q;
      event_trace.rs2_addr = rs2_addr_q;
      event_trace.rs1_data = rs1_data_q;
      event_trace.rs2_data = rs2_data_q;
      if (is_load || is_store) begin
        event_trace.mem_valid = 1'b1;
        event_trace.mem_kind = is_load ? PMA_LOAD : PMA_STORE;
        event_trace.mem_addr = mem_addr_q;
      end
      if (state_q == ST_COMMIT) begin
        event_trace.kind = EVENT_RETIRE;
        event_trace.pc_after = next_pc_q;
        event_trace.mstatus = mstatus_q;
        event_trace.mepc = mepc_q;
        event_trace.mcause = mcause_q;
        event_trace.mtval = mtval_q;
        if (rd_addr_q != 5'd0) begin
          event_trace.rd_write = 1'b1;
          event_trace.rd_addr = rd_addr_q;
          event_trace.rd_data = result_q;
        end
        if (is_load) begin
          event_trace.mem_rmask = mem_mask;
          event_trace.mem_rdata = mem_rdata_q;
        end
        if (is_store) begin
          event_trace.mem_wmask = req_q.wstrb;
          event_trace.mem_wdata = req_q.wdata;
        end
      end else begin
        event_trace.kind = EVENT_EXCEPTION;
        event_trace.pc_after = MTVEC_RESET;
        event_trace.trap_cause = trap_cause_q;
        event_trace.trap_tval = trap_tval_q;
        event_trace.mstatus = trap_mstatus;
        event_trace.mepc = inst_pc_q;
        event_trace.mcause = trap_cause_q;
        event_trace.mtval = trap_tval_q;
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
      trap_cause_q <= '0;
      trap_tval_q <= '0;
      mstatus_q <= 32'h00001800;
      mepc_q <= '0;
      mcause_q <= '0;
      mtval_q <= '0;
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
          if (pc_q[1:0] != 2'b00) begin
            trap_cause_q <= 32'd0;
            trap_tval_q <= pc_q;
            state_q <= ST_TRAP;
          end else if (!pma_allow) begin
            trap_cause_q <= 32'd1;
            trap_tval_q <= pc_q;
            state_q <= ST_TRAP;
          end else begin
            req_q <= '{addr: pc_q, wdata: 32'b0, wstrb: 4'b0,
                       size: 2'd2, write: 1'b0, instr: 1'b1};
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
              trap_tval_q <= inst_pc_q;
              state_q <= ST_TRAP;
            end else begin
              inst_word_q <= rsp.rdata;
              inst_valid_q <= 1'b1;
              state_q <= ST_DECODE;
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
          next_pc_q <= inst_pc_q + 32'd4;
          result_q <= alu_result;
          case (op_q)
            OP_LUI, OP_AUIPC, OP_ADDI, OP_SLTI, OP_SLTIU, OP_XORI, OP_ORI, OP_ANDI,
            OP_SLLI, OP_SRLI, OP_SRAI, OP_ADD, OP_SUB, OP_SLL, OP_SLT, OP_SLTU,
            OP_XOR, OP_SRL, OP_SRA, OP_OR, OP_AND,
            OP_FENCE, OP_WFI: state_q <= ST_COMMIT;
            OP_BEQ, OP_BNE, OP_BLT, OP_BGE, OP_BLTU, OP_BGEU: begin
              if (branch_taken && (control_target[1:0] != 2'b00)) begin
                trap_cause_q <= 32'd0;
                trap_tval_q <= control_target;
                state_q <= ST_TRAP;
              end else begin
                if (branch_taken) next_pc_q <= control_target;
                state_q <= ST_COMMIT;
              end
            end
            OP_JAL, OP_JALR: begin
              if (control_target[1:0] != 2'b00) begin
                trap_cause_q <= 32'd0;
                trap_tval_q <= control_target;
                state_q <= ST_TRAP;
              end else begin
                next_pc_q <= control_target;
                state_q <= ST_COMMIT;
              end
            end
            OP_LB, OP_LH, OP_LW, OP_LBU, OP_LHU, OP_SB, OP_SH, OP_SW: begin
              mem_addr_q <= effective_addr;
              if (!mem_aligned) begin
                trap_cause_q <= is_load ? 32'd4 : 32'd6;
                trap_tval_q <= effective_addr;
                state_q <= ST_TRAP;
              end else if (!pma_allow) begin
                trap_cause_q <= is_load ? 32'd5 : 32'd7;
                trap_tval_q <= effective_addr;
                state_q <= ST_TRAP;
              end else begin
                req_q <= '{addr: effective_addr,
                           wdata: (is_store
                                   ? (rs2_data_q << {effective_addr[1:0], 3'b000}) : 32'b0),
                           wstrb: (is_store ? mem_mask : 4'h0),
                           size: mem_size, write: is_store, instr: 1'b0};
                state_q <= ST_MEMORY_REQ;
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
              trap_cause_q <= is_load ? 32'd5 : 32'd7;
              trap_tval_q <= mem_addr_q;
              state_q <= ST_TRAP;
            end else begin
              if (is_load) begin
                result_q <= load_result;
                mem_rdata_q <= rsp.rdata;
              end
              state_q <= ST_COMMIT;
            end
          end
        end
        ST_COMMIT: begin
          if (rd_addr_q != 5'd0) gpr_q[rd_addr_q] <= result_q;
          pc_q <= next_pc_q;
          trace_q <= event_trace;
          event_valid_q <= 1'b1;
          order_q <= order_q + 64'd1;
          state_q <= ST_BOUNDARY;
        end
        ST_TRAP: begin
          mstatus_q <= trap_mstatus;
          mepc_q <= inst_pc_q;
          mcause_q <= trap_cause_q;
          mtval_q <= trap_tval_q;
          pc_q <= MTVEC_RESET;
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
  mem_req_t sim_previous_req_q;
  state_t sim_previous_state_q;

  initial begin
    assert (RAM_BASE[1:0] == 2'b00)
      else $fatal(1, "RAM_BASE must be word-aligned");
    assert ((RAM_BYTES >= 32'h400) && (RAM_BYTES[1:0] == 2'b00))
      else $fatal(1, "RAM_BYTES must be word-aligned and at least 0x400");
    assert (RAM_LIMIT <= 33'h100000000)
      else $fatal(1, "RAM must not wrap the address space");
    assert ((RESET_PC[1:0] == 2'b00) && (RESET_PC >= RAM_BASE)
            && ((33'(RESET_PC) + 33'd4) <= RAM_LIMIT))
      else $fatal(1, "RESET_PC must address a complete aligned RAM word");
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
      sim_previous_req_q <= '0;
      sim_previous_state_q <= ST_BOUNDARY;
      assert (!req_valid && !rsp_ready && !pma_valid && !event_valid)
        else $fatal(1, "Core activity during reset");
    end else begin
      sim_stalled_q <= req_valid && !req_ready;
      sim_store_completed_q <= (state_q == ST_MEMORY_WAIT)
                            && rsp_fire && !rsp.error && is_store;
      sim_previous_req_q <= req;
      sim_previous_state_q <= state_q;
      if (sim_stalled_q) begin
        assert (req_valid && (req == sim_previous_req_q))
          else $fatal(1, "Stalled request changed");
      end
      if (sim_store_completed_q) begin
        assert (state_q == ST_COMMIT)
          else $fatal(1, "Successful store did not proceed directly to COMMIT");
      end
      if (sim_previous_state_q == ST_COMMIT) begin
        assert (event_valid && (trace.kind == EVENT_RETIRE))
          else $fatal(1, "COMMIT did not emit a retirement event");
      end
      if (sim_previous_state_q == ST_TRAP) begin
        assert (event_valid && (trace.kind == EVENT_EXCEPTION) && !trace.rd_write
                && (trace.rd_addr == 5'b0) && (trace.rd_data == 32'b0)
                && (trace.mem_rmask == 4'b0) && (trace.mem_wmask == 4'b0)
                && !trace.csr_valid)
          else $fatal(1, "TRAP emitted an invalid exception event");
      end
      assert (gpr_q[0] == 32'b0)
        else $fatal(1, "x0 changed");
      assert ((pc_q[1:0] == 2'b00) && (mepc_q[1:0] == 2'b00))
        else $fatal(1, "Architectural PC or mepc is misaligned");
      assert (!rsp_valid || sim_outstanding_q)
        else $fatal(1, "Response without an outstanding request");
      assert (!req_valid || !sim_outstanding_q)
        else $fatal(1, "New request while a transaction is outstanding");
      assert (sim_outstanding_q == ((state_q == ST_FETCH_WAIT)
                                   || (state_q == ST_MEMORY_WAIT)))
        else $fatal(1, "Outstanding transaction disagrees with wait state");
      assert (!(req_fire && rsp_fire))
        else $fatal(1, "Request and response accepted on the same edge");
      assert (!(req_valid && req.instr && sim_instruction_pending_q))
        else $fatal(1, "Fetch while an instruction is pending");
      assert (!req_valid || (req.size == 2'd0)
              || ((req.size == 2'd1) && (req.addr[0] == 1'b0))
              || ((req.size == 2'd2) && (req.addr[1:0] == 2'b00)))
        else $fatal(1, "Invalid size or misaligned bus request");
      if (req_valid && req.instr) begin
        assert ((req.size == 2'd2) && !req.write && (req.wstrb == 4'b0))
          else $fatal(1, "Instruction fetch is not a word read");
      end
      if (req_valid && !req.instr) begin
        assert (sim_instruction_pending_q && inst_valid_q && (is_load || is_store))
          else $fatal(1, "Data request without a legal pending memory instruction");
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
      if (state_q == ST_COMMIT) begin
        assert (inst_valid_q && (op_q != OP_ILLEGAL)
                && (op_q != OP_ECALL) && (op_q != OP_EBREAK))
          else $fatal(1, "Faulting or absent instruction reached COMMIT");
      end
    end
  end
`endif
endmodule
