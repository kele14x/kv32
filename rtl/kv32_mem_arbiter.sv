module kv32_mem_arbiter (
  input  logic clk,
  input  logic rst,
  input  logic ifu_req_valid,
  output logic ifu_req_ready,
  input  kv32_pkg::mem_req_t ifu_req,
  output logic ifu_rsp_valid,
  input  logic ifu_rsp_ready,
  output kv32_pkg::mem_rsp_t ifu_rsp,
  input  logic lsu_req_valid,
  output logic lsu_req_ready,
  input  kv32_pkg::mem_req_t lsu_req,
  output logic lsu_rsp_valid,
  input  logic lsu_rsp_ready,
  output kv32_pkg::mem_rsp_t lsu_rsp,
  input  logic lsu_lock,
  output logic req_valid,
  input  logic req_ready,
  output kv32_pkg::mem_req_t req,
  input  logic rsp_valid,
  output logic rsp_ready,
  input  kv32_pkg::mem_rsp_t rsp
);
  import kv32_pkg::*;

  typedef enum logic [1:0] {ARB_IDLE, ARB_REQ, ARB_WAIT} state_t;
  state_t state_q;
  logic owner_lsu_q;
  mem_req_t req_q;
  logic awaiting_response, can_accept, req_fire, rsp_fire, ifu_fire, lsu_fire;

  assign req_valid = !rst && state_q == ARB_REQ;
  assign req = req_q;
  assign req_fire = req_valid && req_ready;

  // The response path uses only the current owner, never the next grant.
  assign awaiting_response = !rst && state_q == ARB_WAIT;
  assign rsp_ready = awaiting_response && (owner_lsu_q ? lsu_rsp_ready : ifu_rsp_ready);
  assign ifu_rsp_valid = awaiting_response && !owner_lsu_q && rsp_valid;
  assign lsu_rsp_valid = awaiting_response && owner_lsu_q && rsp_valid;
  assign ifu_rsp = rsp;
  assign lsu_rsp = rsp;
  assign rsp_fire = rsp_valid && rsp_ready;

  assign can_accept = !rst && (state_q == ARB_IDLE || rsp_fire);
  assign lsu_req_ready = can_accept;
  assign ifu_req_ready = can_accept && !lsu_req_valid && !lsu_lock;
  assign lsu_fire = lsu_req_valid && lsu_req_ready;
  assign ifu_fire = ifu_req_valid && ifu_req_ready;

  always_ff @(posedge clk) begin
    if (rst) begin
      state_q <= ARB_IDLE;
    end else if (lsu_fire || ifu_fire) begin
      // Idle capture or turnover on the old response edge. New external valid
      // comes from ARB_REQ on the following cycle, not from an internal valid.
      req_q <= lsu_fire ? lsu_req : ifu_req;
      owner_lsu_q <= lsu_fire;
      state_q <= ARB_REQ;
    end else if (req_fire) begin
      state_q <= ARB_WAIT;
    end else if (rsp_fire) begin
      state_q <= ARB_IDLE;
    end
  end

`ifndef SYNTHESIS
  assert property (@(posedge clk) rst |-> !(req_valid || rsp_ready || ifu_req_ready ||
                                          lsu_req_ready || ifu_rsp_valid || lsu_rsp_valid))
    else $fatal(1, "Arbiter handshake during reset");
  assert property (@(posedge clk) disable iff (rst)
    req_valid && !req_ready |=> req_valid && $stable(req) && $stable(owner_lsu_q))
    else $fatal(1, "Arbiter changed a stalled external request or its owner");
  assert property (@(posedge clk) disable iff (rst) !(req_fire && rsp_fire))
    else $fatal(1, "External request and response handshook on the same edge");
  assert property (@(posedge clk) disable iff (rst) !(ifu_fire && lsu_fire) &&
    !(ifu_fire && lsu_lock) && !(ifu_rsp_valid && lsu_rsp_valid))
    else $fatal(1, "Arbiter violated exclusive ownership or LSU lock");
  assert property (@(posedge clk) disable iff (rst)
    state_q == ARB_WAIT && !rsp_fire |=> state_q == ARB_WAIT && $stable(owner_lsu_q))
    else $fatal(1, "Arbiter replaced the owner before its response handshook");
`endif
endmodule
