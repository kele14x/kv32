module kv32_core #(
  parameter bit TRACE_EN = 1'b1
) (
  input logic clk, rst, irq_msip, irq_mtip, irq_meip,
  output logic req_valid,
  input logic req_ready,
  output kv32_pkg::mem_req_t req,
  input logic rsp_valid,
  output logic rsp_ready,
  input kv32_pkg::mem_rsp_t rsp,
  output logic if_pma_valid, data_pma_valid,
  output kv32_pkg::pma_req_t if_pma, data_pma,
  input logic if_pma_allow, data_pma_allow,
  output logic event_valid,
  output kv32_pkg::trace_t trace
);
  import kv32_pkg::*;

  logic if_ex_valid, if_ex_ready, ex_cm_valid, ex_cm_ready, operands_ready;
  if_ex_t if_ex;
  ex_cm_t ex_cm;
  logic rd_write;
  logic [4:0] rs1_addr, rs2_addr, rd_addr;
  logic [31:0] rs1_data, rs2_data, rd_data;
  logic redirect_valid, ex_redirect, cm_redirect;
  logic [31:0] redirect_pc, ex_target, cm_target;
  logic ifu_req_valid, ifu_req_ready, ifu_rsp_valid, ifu_rsp_ready;
  logic lsu_req_valid, lsu_req_ready, lsu_rsp_valid, lsu_rsp_ready, lsu_lock;
  mem_req_t ifu_req, lsu_req;
  mem_rsp_t ifu_rsp, lsu_rsp;

  assign redirect_valid = cm_redirect || ex_redirect;
  assign redirect_pc = cm_redirect ? cm_target : ex_target;

  kv32_ifu ifu (
    .clk, .rst, .redirect_valid, .redirect_pc,
    .pma_valid(if_pma_valid), .pma(if_pma), .pma_allow(if_pma_allow),
    .req_valid(ifu_req_valid), .req_ready(ifu_req_ready), .req(ifu_req),
    .rsp_valid(ifu_rsp_valid), .rsp_ready(ifu_rsp_ready), .rsp(ifu_rsp),
    .out_valid(if_ex_valid), .out_ready(if_ex_ready), .out_payload(if_ex)
  );

  kv32_exu #(.TRACE_EN(TRACE_EN)) exu (
    .clk, .rst, .flush(cm_redirect), .operands_ready,
    .in_valid(if_ex_valid), .in_ready(if_ex_ready), .in_payload(if_ex),
    .out_valid(ex_cm_valid), .out_ready(ex_cm_ready), .out_payload(ex_cm),
    .rs1_addr, .rs2_addr, .rs1_data, .rs2_data,
    .redirect_valid(ex_redirect), .redirect_pc(ex_target)
  );
  kv32_gpr gpr (.clk, .rst, .rs1_addr, .rs2_addr, .rs1_data, .rs2_data, .rd_write, .rd_addr, .rd_data);

  kv32_commit #(.TRACE_EN(TRACE_EN)) commit_stage (
    .clk, .rst, .irq_msip, .irq_mtip, .irq_meip,
    .in_valid(ex_cm_valid), .in_ready(ex_cm_ready), .in_payload(ex_cm), .operands_ready,
    .redirect_valid(cm_redirect), .redirect_pc(cm_target), .rd_write, .rd_addr, .rd_data,
    .pma_valid(data_pma_valid), .pma(data_pma), .pma_allow(data_pma_allow),
    .req_valid(lsu_req_valid), .req_ready(lsu_req_ready), .req(lsu_req),
    .rsp_valid(lsu_rsp_valid), .rsp_ready(lsu_rsp_ready), .rsp(lsu_rsp), .atomic_lock(lsu_lock),
    .event_valid, .trace
  );

  kv32_mem_arbiter arbiter (
    .clk, .rst,
    .ifu_req_valid, .ifu_req_ready, .ifu_req, .ifu_rsp_valid, .ifu_rsp_ready, .ifu_rsp,
    .lsu_req_valid, .lsu_req_ready, .lsu_req, .lsu_rsp_valid, .lsu_rsp_ready, .lsu_rsp, .lsu_lock,
    .req_valid, .req_ready, .req, .rsp_valid, .rsp_ready, .rsp
  );

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (rst) begin
      assert (!req_valid && !rsp_ready && !if_pma_valid && !data_pma_valid && !redirect_valid && !lsu_lock)
        else $fatal(1, "Core interface active during reset");
    end else begin
      assert (!ex_redirect || (ex_cm_valid && ex_cm_ready && !cm_redirect));
      assert (!redirect_valid || !(if_ex_valid && if_ex_ready));
      assert (!cm_redirect || !(ex_cm_valid && ex_cm_ready));
      assert (!lsu_lock || !(ifu_req_valid && ifu_req_ready));
    end
  end
`endif
endmodule
