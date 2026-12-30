module kv32_commit #(
  parameter bit TRACE_EN = 1'b1
) (
  input  logic clk,
  input  logic rst,
  input  logic irq_meip, irq_msip, irq_mtip,
  input  logic in_valid,
  output logic in_ready,
  input  kv32_pkg::ex_cm_t in_payload,
  output logic operands_ready,
  output logic redirect_valid,
  output logic [31:0] redirect_pc,
  output logic rd_write,
  output logic [4:0] rd_addr,
  output logic [31:0] rd_data,
  output logic pma_valid,
  output kv32_pkg::pma_req_t pma,
  input  logic pma_allow,
  output logic req_valid,
  input  logic req_ready,
  output kv32_pkg::mem_req_t req,
  input  logic rsp_valid,
  output logic rsp_ready,
  input  kv32_pkg::mem_rsp_t rsp,
  output logic atomic_lock,
  output logic event_valid,
  output kv32_pkg::trace_t trace
);
  import kv32_pkg::*;

  typedef enum logic [1:0] {CM_IDLE, CM_EXEC, CM_LSU_WAIT, CM_TRAP} state_t;
  typedef struct packed {
    logic is_interrupt;
    logic [3:0] cause;
    logic [31:0] epc, tval;
  } trap_t;

  state_t state_q, state_d;
  ex_cm_t payload_q;
  trap_t trap_q, trap_d;
  logic [31:0] arch_pc_q, event_pc;
  logic ex_cm_fire, retire, trap_entry, exception_entry, interrupt_entry, mret_retire;
  logic reservation_clear;

  logic cmd_valid, cmd_ready, cmd_fire;
  lsu_desc_t cmd_payload;
  logic result_valid, result_ready, result_fire;
  lsu_result_t result_payload;

  logic csr_valid, csr_legal, csr_read, csr_write;
  logic [31:0] csr_rdata, csr_wdata, csr_wvalue;
  logic [31:0] mtvec, mepc, trap_cause;
  logic [27:0] unused_irq_cause_hi;
  logic [3:0] irq_cause;
  logic irq_eligible;
  logic [31:0] post_mstatus, post_mepc, post_mcause, post_mtval;

  logic event_fire, event_valid_q;
  logic [63:0] order_q;
  trace_t event_trace, trace_q;

  assign operands_ready = !rst && (state_q == CM_IDLE);
  assign in_ready = operands_ready && !irq_eligible;
  assign ex_cm_fire = in_valid && in_ready;

  assign cmd_valid = !rst && (state_q == CM_EXEC) && !payload_q.exception.valid &&
                     (payload_q.op == CM_OP_LSU);
  assign cmd_payload = payload_q.lsu;
  assign cmd_fire = cmd_valid && cmd_ready;
  assign result_ready = !rst;
  assign result_fire = result_valid && result_ready;

  kv32_lsu u_lsu (
    .clk, .rst, .reservation_clear,
    .cmd_valid, .cmd_ready, .cmd_payload, .result_valid, .result_ready, .result_payload,
    .pma_valid, .pma, .pma_allow, .req_valid, .req_ready, .req, .rsp_valid, .rsp_ready, .rsp,
    .atomic_lock
  );

  assign csr_valid = !rst && (state_q == CM_EXEC) && !payload_q.exception.valid &&
                     (payload_q.op == CM_OP_CSR);
  assign csr_read = csr_valid && payload_q.csr.read_en;
  // This is a write intent for permission checking; the bank gates the write with retire.
  assign csr_write = csr_valid && payload_q.csr.write_en;
  always_comb begin
    case (payload_q.csr.op)
      CSR_SET:   csr_wdata = csr_rdata | payload_q.csr.src;
      CSR_CLEAR: csr_wdata = csr_rdata & ~payload_q.csr.src;
      default:   csr_wdata = payload_q.csr.src;
    endcase
  end

  assign trap_entry = !rst && (state_q == CM_TRAP);
  assign exception_entry = trap_entry && !trap_q.is_interrupt;
  assign interrupt_entry = trap_entry && trap_q.is_interrupt;
  assign trap_cause = {trap_q.is_interrupt, 27'b0, trap_q.cause};
  assign mret_retire = retire && (payload_q.op == CM_OP_MRET);
  assign redirect_valid = trap_entry || mret_retire;
  assign redirect_pc = trap_entry ? mtvec : (mret_retire ? mepc : 32'b0);
  assign reservation_clear = redirect_valid;

  kv32_csr u_csr (
    .clk, .rst, .irq_msip, .irq_mtip, .irq_meip,
    .csr_valid, .csr_addr(payload_q.csr.addr), .csr_write, .csr_wdata,
    .retire, .trap_enter(trap_entry), .mret(mret_retire),
    .trap_pc(trap_q.epc), .trap_cause, .trap_tval(trap_q.tval),
    .csr_legal, .csr_rdata, .csr_wvalue, .mtvec, .mepc, .irq_eligible,
    .irq_cause({unused_irq_cause_hi, irq_cause}),
    .post_mstatus, .post_mepc, .post_mcause, .post_mtval
  );

  always_comb begin
    state_d = state_q;
    trap_d = trap_q;
    retire = 1'b0;
    if (rst) begin
      state_d = CM_IDLE;
      trap_d = '0;
    end else begin
      case (state_q)
        CM_IDLE: begin
          if (irq_eligible) begin
            trap_d = '{is_interrupt: 1'b1, cause: irq_cause, epc: arch_pc_q, tval: 32'b0};
            state_d = CM_TRAP;
          end else if (ex_cm_fire) begin
            state_d = CM_EXEC;
          end
        end
        CM_EXEC: begin
          if (payload_q.exception.valid) begin
            trap_d = '{is_interrupt: 1'b0, cause: payload_q.exception.cause,
                       epc: payload_q.pc, tval: payload_q.exception.tval};
            state_d = CM_TRAP;
          end else begin
            case (payload_q.op)
              CM_OP_NORMAL, CM_OP_FENCE, CM_OP_MRET: begin
                retire = 1'b1;
                state_d = CM_IDLE;
              end
              CM_OP_CSR: begin
                if (csr_legal) begin
                  retire = 1'b1;
                  state_d = CM_IDLE;
                end else begin
                  // M1 reports zero mtval for illegal CSR accesses.
                  trap_d = '{is_interrupt: 1'b0, cause: 4'd2, epc: payload_q.pc, tval: 32'b0};
                  state_d = CM_TRAP;
                end
              end
              CM_OP_LSU: if (cmd_fire) state_d = CM_LSU_WAIT;
              default: begin
                trap_d = '{is_interrupt: 1'b0, cause: 4'd2, epc: payload_q.pc, tval: 32'b0};
                state_d = CM_TRAP;
              end
            endcase
          end
        end
        CM_LSU_WAIT: begin
          if (result_fire) begin
            if (result_payload.exception.valid) begin
              trap_d = '{is_interrupt: 1'b0, cause: result_payload.exception.cause,
                         epc: payload_q.pc, tval: result_payload.exception.tval};
              state_d = CM_TRAP;
            end else begin
              retire = 1'b1;
              state_d = CM_IDLE;
            end
          end
        end
        CM_TRAP: state_d = CM_IDLE;
      endcase
    end
  end

  always_comb begin
    rd_write = 1'b0;
    rd_addr = '0;
    rd_data = '0;
    if (retire && payload_q.rd_write && (payload_q.rd_addr != 5'd0)) begin
      case (payload_q.op)
        CM_OP_NORMAL, CM_OP_LSU: rd_write = 1'b1;
        CM_OP_CSR: rd_write = csr_read;
        default: begin end
      endcase
      if (rd_write) begin
        rd_addr = payload_q.rd_addr;
        case (payload_q.op)
          CM_OP_LSU: rd_data = result_payload.data;
          CM_OP_CSR: rd_data = csr_rdata;
          default:   rd_data = payload_q.rd_data;
        endcase
      end
    end
  end

  assign event_fire = retire || trap_entry;
  assign event_pc = redirect_valid ? redirect_pc : payload_q.next_pc;
  assign event_valid = !rst && event_valid_q;
  assign trace = (!rst && TRACE_EN) ? trace_q : trace_t'('0);

  // Build only from committed actions. Keep the internal trace available to
  // simulation checks even when the public payload is disabled.
  always_comb begin
    event_trace = '0;
    if (event_fire) begin
      event_trace.kind = retire ? EVENT_RETIRE : (exception_entry ? EVENT_EXCEPTION : EVENT_INTERRUPT);
      event_trace.order = order_q;
      event_trace.pc_before = arch_pc_q;
      event_trace.pc_after = event_pc;
      event_trace.mstatus = post_mstatus;
      event_trace.mepc = post_mepc;
      event_trace.mcause = post_mcause;
      event_trace.mtval = post_mtval;
      if (!interrupt_entry) begin
        if (payload_q.inst_valid) begin
          event_trace.insn_valid = 1'b1;
          event_trace.insn = payload_q.raw_inst;
          event_trace.rs1_addr = payload_q.rs1_addr;
          event_trace.rs2_addr = payload_q.rs2_addr;
          event_trace.rs1_data = payload_q.rs1_data;
          event_trace.rs2_data = payload_q.rs2_data;
        end
        if (!payload_q.exception.valid && (payload_q.op == CM_OP_LSU)) begin
          event_trace.mem_valid = 1'b1;
          event_trace.mem_kind = payload_q.lsu.kind;
          event_trace.mem_addr = payload_q.lsu.addr;
        end
      end
      if (retire) begin
        event_trace.rd_write = rd_write;
        event_trace.rd_addr = rd_addr;
        event_trace.rd_data = rd_data;
        if (csr_valid) begin
          event_trace.csr_valid = 1'b1;
          event_trace.csr_addr = payload_q.csr.addr;
          event_trace.csr_read = csr_read;
          event_trace.csr_write = csr_write;
          if (csr_read)  event_trace.csr_rdata = csr_rdata;
          if (csr_write) event_trace.csr_wdata = csr_wvalue;
        end
        if (event_trace.mem_valid) begin
          event_trace.mem_rmask = result_payload.mem.rmask;
          event_trace.mem_wmask = result_payload.mem.wmask;
          event_trace.mem_rdata = result_payload.mem.rdata;
          event_trace.mem_wdata = result_payload.mem.wdata;
        end
      end else begin
        event_trace.trap_cause = trap_cause;
        event_trace.trap_tval = trap_q.tval;
      end
    end
  end

  always_ff @(posedge clk) begin
    state_q <= state_d;
    trap_q <= trap_d;
    if (ex_cm_fire) payload_q <= in_payload;
    if (rst) begin
      arch_pc_q <= RESET_PC;
      order_q <= '0;
      event_valid_q <= 1'b0;
      trace_q <= '0;
    end else begin
      event_valid_q <= event_fire;
      trace_q <= event_trace;
      if (event_fire) begin
        arch_pc_q <= event_pc;
        order_q <= order_q + 64'd1;
      end
    end
  end

`ifndef SYNTHESIS
  logic sim_cmd_pending_q, sim_bus_pending_q;
  logic req_fire, rsp_fire;
  assign req_fire = req_valid && req_ready;
  assign rsp_fire = rsp_valid && rsp_ready;

  bit sim_history_valid;
  initial sim_history_valid = 1'b0;
  always @(posedge clk) sim_history_valid <= 1'b1;
  assert property (@(posedge clk)
    sim_history_valid && $past(ex_cm_fire) |-> rst || ((state_q == CM_EXEC) && (payload_q == $past(in_payload))))
    else $fatal(1, "Commit did not latch EX/CM payload");
  assert property (@(posedge clk)
    sim_history_valid && $past(cmd_valid && !cmd_ready) |-> rst || (cmd_valid && $stable(cmd_payload)))
    else $fatal(1, "Commit changed a stalled LSU command");
  assert property (@(posedge clk)
    sim_history_valid && $past(!rst && !event_fire) |-> $stable(arch_pc_q) && $stable(order_q))
    else $fatal(1, "Commit changed PC or order without an event");
  assert property (@(posedge clk)
    sim_history_valid && $past(event_fire) |-> event_valid_q && (arch_pc_q == $past(event_pc)) &&
                                              (trace_q.pc_before == $past(arch_pc_q)) &&
                                              (order_q == $past(order_q) + 64'd1))
    else $fatal(1, "Commit did not register the event, PC and order on the same edge");
  assert property (@(posedge clk)
    sim_history_valid && $past(!event_fire) |-> !event_valid_q)
    else $fatal(1, "Commit reported a spurious event");

  always_ff @(posedge clk) begin
    if (rst) begin
      sim_cmd_pending_q <= 1'b0;
      sim_bus_pending_q <= 1'b0;
      assert (!in_ready && !operands_ready && !cmd_valid && !result_ready && !retire &&
              !rd_write && !event_valid && !redirect_valid && !pma_valid && !req_valid &&
              !rsp_ready && !atomic_lock)
        else $fatal(1, "Commit/LSU leaked control during reset");
    end else begin
      assert ($onehot0({retire, exception_entry, interrupt_entry}) && !(retire && ex_cm_fire) &&
              (operands_ready == (state_q == CM_IDLE)) && (in_ready == (operands_ready && !irq_eligible)))
        else $fatal(1, "Commit boundary or event exclusivity violated");
      assert (!ex_cm_fire || (in_payload.pc == arch_pc_q))
        else $fatal(1, "Accepted instruction PC disagrees with architectural PC");
      assert (result_ready && (!result_valid || (state_q == CM_LSU_WAIT)) &&
              (sim_cmd_pending_q == (state_q == CM_LSU_WAIT)) &&
              !(cmd_fire && sim_cmd_pending_q) && !(result_fire && !sim_cmd_pending_q))
        else $fatal(1, "Commit/LSU command-result conservation violated");
      if (cmd_fire) sim_cmd_pending_q <= 1'b1;
      if (result_fire) sim_cmd_pending_q <= 1'b0;
      assert ((!req_fire || (sim_cmd_pending_q && !sim_bus_pending_q)) &&
              (!rsp_fire || sim_bus_pending_q))
        else $fatal(1, "Commit/LSU data port does not have exactly one response per request");
      if (req_fire) sim_bus_pending_q <= 1'b1;
      if (rsp_fire) sim_bus_pending_q <= 1'b0;
      assert (!trap_entry || (!sim_cmd_pending_q && !sim_bus_pending_q && !atomic_lock && !req_valid))
        else $fatal(1, "Trap entry with an architectural data access pending");
      if (state_q == CM_LSU_WAIT) begin
        assert (retire == (result_fire && !result_payload.exception.valid))
          else $fatal(1, "LSU success must retire on the result edge; errors must not retire");
      end
      if (event_valid_q) begin
        // Compare the sampled next-state snapshot with the bank's actual flops,
        // not its current next-state view (which may describe the following edge).
        assert ((trace_q.pc_after == arch_pc_q) && (trace_q.order == order_q - 64'd1) &&
                (trace_q.mstatus == u_csr.mstatus_q) && (trace_q.mepc == u_csr.mepc_q) &&
                (trace_q.mcause == u_csr.mcause_q) && (trace_q.mtval == u_csr.mtval_q))
          else $fatal(1, "Commit event snapshot disagrees with committed state");
        if (trace_q.kind != EVENT_RETIRE) begin
          assert (!trace_q.rd_write && !trace_q.csr_valid &&
                  ({trace_q.mem_rmask, trace_q.mem_wmask, trace_q.mem_rdata, trace_q.mem_wdata} == '0))
            else $fatal(1, "Trap event reported a retirement side effect");
        end
      end
    end
  end
`endif
endmodule
