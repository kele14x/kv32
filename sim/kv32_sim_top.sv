// Flat simulation interface: C++ drives RAM; MMIO and UART run in RTL.
module kv32_sim_top #(
  parameter bit CHECK_TRACE_OFF = 1'b0
) (
  input logic clk, rst, irq_meip,
  output logic uart_tx,
  output logic req_valid,
  input logic req_ready,
  output logic [31:0] req_addr, req_wdata,
  output logic [3:0] req_wstrb,
  output logic [1:0] req_size,
  output logic req_write, req_instr,
  input logic rsp_valid,
  output logic rsp_ready,
  input logic [31:0] rsp_rdata,
  input logic rsp_error,
  output logic mon_req_valid, mon_req_ready,
  output logic [31:0] mon_req_addr, mon_req_wdata,
  output logic [3:0] mon_req_wstrb,
  output logic [1:0] mon_req_size,
  output logic mon_req_write, mon_req_instr,
  output logic mon_rsp_valid, mon_rsp_ready,
  output logic [31:0] mon_rsp_rdata,
  output logic mon_rsp_error,
  output logic event_valid,
  output logic [1:0] event_kind,
  output logic [63:0] event_order,
  output logic [31:0] event_pc_before, event_pc_after,
  output logic event_insn_valid,
  output logic [31:0] event_insn,
  output logic [4:0] event_rs1_addr, event_rs2_addr,
  output logic [31:0] event_rs1_data, event_rs2_data,
  output logic event_rd_write,
  output logic [4:0] event_rd_addr,
  output logic [31:0] event_rd_data,
  output logic event_mem_valid,
  output logic [2:0] event_mem_kind,
  output logic [31:0] event_mem_addr,
  output logic [3:0] event_mem_rmask, event_mem_wmask,
  output logic [31:0] event_mem_rdata, event_mem_wdata,
  output logic event_csr_valid,
  output logic [11:0] event_csr_addr,
  output logic event_csr_read, event_csr_write,
  output logic [31:0] event_csr_rdata, event_csr_wdata,
  output logic [31:0] event_trap_cause, event_trap_tval,
  output logic [31:0] event_mstatus, event_mepc, event_mcause, event_mtval,
  output logic pipe_redirect, pipe_flush,
  output logic [31:0] pipe_redirect_pc,
  output logic pipe_if_req, pipe_if_pma_fault, pipe_if_response, pipe_data_response,
  output logic [31:0] pipe_if_req_addr, pipe_if_pma_addr,
  output logic pipe_if_ex, pipe_ex_cm, pipe_memory, pipe_retire, pipe_trap,
  output logic [31:0] pipe_if_pc, pipe_if_raw, pipe_if_word, pipe_if_tval,
  output logic pipe_if_insn_valid,
  output logic [3:0] pipe_if_cause,
  output logic [31:0] pipe_ex_pc, pipe_ex_raw,
  output logic pipe_ex_insn_valid
);
  import kv32_pkg::*;
  mem_req_t req, mon_req;
  mem_rsp_t rsp, mon_rsp;
  trace_t trace;

  assign {req_addr, req_wdata, req_wstrb, req_size, req_write, req_instr}
       = {req.addr, req.wdata, req.wstrb, req.size, req.write, req.instr};
  assign rsp = '{rdata: rsp_rdata, error: rsp_error};
  assign {mon_req_addr, mon_req_wdata, mon_req_wstrb, mon_req_size, mon_req_write, mon_req_instr}
       = {mon_req.addr, mon_req.wdata, mon_req.wstrb, mon_req.size, mon_req.write, mon_req.instr};
  assign mon_rsp_rdata = mon_rsp.rdata;
  assign mon_rsp_error = mon_rsp.error;

  kv32_platform platform (
    .clk, .rst, .irq_meip, .uart_tx,
    .ram_req_valid(req_valid), .ram_req_ready(req_ready), .ram_req(req),
    .ram_rsp_valid(rsp_valid), .ram_rsp_ready(rsp_ready), .ram_rsp(rsp),
    .mon_req_valid, .mon_req_ready, .mon_req,
    .mon_rsp_valid, .mon_rsp_ready, .mon_rsp,
    .event_valid, .trace
  );

  assign pipe_redirect = platform.core.redirect_valid;
  assign pipe_redirect_pc = platform.core.redirect_pc;
  assign pipe_flush = platform.core.cm_redirect;
  assign pipe_if_req = platform.core.ifu_req_valid && platform.core.ifu_req_ready;
  assign pipe_if_req_addr = platform.core.ifu_req.addr;
  assign pipe_if_pma_fault = platform.if_pma_valid && !platform.if_pma_allow && !platform.core.ifu_rsp_ready;
  assign pipe_if_pma_addr = platform.if_pma.addr;
  assign pipe_if_response = platform.core.ifu_rsp_valid && platform.core.ifu_rsp_ready;
  assign pipe_data_response = platform.core.lsu_rsp_valid && platform.core.lsu_rsp_ready;
  assign pipe_if_ex = platform.core.if_ex_valid && platform.core.if_ex_ready;
  assign pipe_ex_cm = platform.core.ex_cm_valid && platform.core.ex_cm_ready;
  assign pipe_memory = platform.core.ex_cm.op == CM_OP_LSU && !platform.core.ex_cm.exception.valid;
  assign pipe_retire = platform.core.commit_stage.retire;
  assign pipe_trap = platform.core.commit_stage.trap_entry;
  assign {pipe_if_pc, pipe_if_raw, pipe_if_word, pipe_if_tval, pipe_if_insn_valid, pipe_if_cause} =
    {platform.core.if_ex.pc, platform.core.if_ex.raw_inst, platform.core.if_ex.inst,
     platform.core.if_ex.exception.tval, platform.core.if_ex.inst_valid, platform.core.if_ex.exception.cause};
  assign {pipe_ex_pc, pipe_ex_raw, pipe_ex_insn_valid} =
    {platform.core.ex_cm.pc, platform.core.ex_cm.raw_inst, platform.core.ex_cm.inst_valid};

  if (CHECK_TRACE_OFF) begin : gen_trace_off
    logic alt_req_valid, alt_rsp_ready, alt_uart, alt_event;
    logic alt_mon_req_valid, alt_mon_req_ready, alt_mon_rsp_valid, alt_mon_rsp_ready;
    mem_req_t alt_req, alt_mon_req;
    mem_rsp_t alt_mon_rsp;
    trace_t alt_trace;
    kv32_platform #(.TRACE_EN(1'b0)) untraced (
      .clk, .rst, .irq_meip, .uart_tx(alt_uart),
      .ram_req_valid(alt_req_valid), .ram_req_ready(req_ready), .ram_req(alt_req),
      .ram_rsp_valid(rsp_valid), .ram_rsp_ready(alt_rsp_ready), .ram_rsp(rsp),
      .mon_req_valid(alt_mon_req_valid), .mon_req_ready(alt_mon_req_ready), .mon_req(alt_mon_req),
      .mon_rsp_valid(alt_mon_rsp_valid), .mon_rsp_ready(alt_mon_rsp_ready), .mon_rsp(alt_mon_rsp),
      .event_valid(alt_event), .trace(alt_trace)
    );
    always_ff @(posedge clk) if (!rst) begin
      assert (alt_trace == trace_t'('0));
      assert ({alt_req_valid, alt_rsp_ready, alt_uart, alt_event, alt_mon_req_valid,
               alt_mon_req_ready, alt_mon_rsp_valid, alt_mon_rsp_ready} ==
              {req_valid, rsp_ready, uart_tx, event_valid, mon_req_valid,
               mon_req_ready, mon_rsp_valid, mon_rsp_ready});
      assert (!req_valid || alt_req == req);
      assert (!mon_req_valid || alt_mon_req == mon_req);
      assert (!mon_rsp_valid || alt_mon_rsp == mon_rsp);
      assert (untraced.core.rd_write == platform.core.rd_write);
      assert (!platform.core.rd_write ||
              {untraced.core.rd_addr, untraced.core.rd_data} == {platform.core.rd_addr, platform.core.rd_data});
      assert (!event_valid || untraced.core.commit_stage.arch_pc_q == trace.pc_after);
    end
  end

  assign event_kind = trace.kind;
  assign event_order = trace.order;
  assign event_pc_before = trace.pc_before;
  assign event_pc_after = trace.pc_after;
  assign event_insn_valid = trace.insn_valid;
  assign event_insn = trace.insn;
  assign event_rs1_addr = trace.rs1_addr;
  assign event_rs2_addr = trace.rs2_addr;
  assign event_rs1_data = trace.rs1_data;
  assign event_rs2_data = trace.rs2_data;
  assign event_rd_write = trace.rd_write;
  assign event_rd_addr = trace.rd_addr;
  assign event_rd_data = trace.rd_data;
  assign event_mem_valid = trace.mem_valid;
  assign event_mem_kind = trace.mem_kind;
  assign event_mem_addr = trace.mem_addr;
  assign event_mem_rmask = trace.mem_rmask;
  assign event_mem_wmask = trace.mem_wmask;
  assign event_mem_rdata = trace.mem_rdata;
  assign event_mem_wdata = trace.mem_wdata;
  assign event_csr_valid = trace.csr_valid;
  assign event_csr_addr = trace.csr_addr;
  assign event_csr_read = trace.csr_read;
  assign event_csr_write = trace.csr_write;
  assign event_csr_rdata = trace.csr_rdata;
  assign event_csr_wdata = trace.csr_wdata;
  assign event_trap_cause = trace.trap_cause;
  assign event_trap_tval = trace.trap_tval;
  assign event_mstatus = trace.mstatus;
  assign event_mepc = trace.mepc;
  assign event_mcause = trace.mcause;
  assign event_mtval = trace.mtval;
endmodule
