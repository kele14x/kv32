// Flat simulation interface: C++ drives RAM; MMIO and UART run in RTL.
module kv32_sim_top (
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
  output logic [31:0] event_mstatus, event_mepc, event_mcause, event_mtval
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
