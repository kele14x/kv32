module kv32_ifu (
  input  logic clk,
  input  logic rst,
  input  logic redirect_valid,
  input  logic [31:0] redirect_pc,
  output logic pma_valid,
  output kv32_pkg::pma_req_t pma,
  input  logic pma_allow,
  output logic req_valid,
  input  logic req_ready,
  output kv32_pkg::mem_req_t req,
  input  logic rsp_valid,
  output logic rsp_ready,
  input  kv32_pkg::mem_rsp_t rsp,
  output logic out_valid,
  input  logic out_ready,
  output kv32_pkg::if_ex_t out_payload
);
  import kv32_pkg::*;

  typedef enum logic [1:0] {IF_REQ, IF_WAIT, IF_DRAIN, IF_FAULT} state_t;
  state_t state_q;
  logic [31:0] fetch_addr_q, req_addr_q;
  logic half_valid_q;
  logic [15:0] half_data_q, response_half;
  logic [31:0] expanded;
  logic compressed_illegal;

  if_ex_t fifo_q [2];
  logic rd_q, wr_q;
  logic [1:0] fifo_count_q, count_after_response;
  logic req_fire, rsp_fire, pop, push, pma_fault;
  logic response_push, response_fault, save_low;
  if_ex_t response_payload, push_payload;

  function automatic if_ex_t access_fault(input logic [31:0] addr, input logic second);
    if_ex_t payload;
    payload = '0;
    payload.pc = second ? addr - 32'd2 : addr;
    payload.exception = '{valid: 1'b1, cause: 4'd1, tval: addr};
    return payload;
  endfunction

  // Ready must not depend on FIFO pop, PMA, redirect, or request arbitration.
  assign rsp_ready = !rst && (state_q == IF_WAIT || state_q == IF_DRAIN);
  assign rsp_fire = rsp_valid && rsp_ready;
  assign out_valid = !rst && !redirect_valid && fifo_count_q != 0;
  assign out_payload = fifo_q[rd_q];
  assign pop = out_valid && out_ready;

  // req_addr_q still describes the old response on a same-edge turnover.
  assign response_half = req_addr_q[1] ? rsp.rdata[31:16] : rsp.rdata[15:0];
  kv32_compressed u_compressed (
    .insn(response_half), .expanded(expanded), .illegal(compressed_illegal)
  );

  always_comb begin
    response_payload = '0;
    response_push = 1'b0;
    save_low = 1'b0;
    if (state_q == IF_WAIT && rsp_fire) begin
      response_push = 1'b1;
      response_payload.pc = req_addr_q;
      response_payload.inst_valid = 1'b1;
      if (rsp.error) begin
        response_payload = access_fault(req_addr_q, half_valid_q);
      end else if (half_valid_q) begin
        response_payload.pc = req_addr_q - 32'd2;
        response_payload.inst = {response_half, half_data_q};
        response_payload.raw_inst = response_payload.inst;
      end else if (response_half[1:0] != 2'b11) begin
        response_payload.is_compressed = 1'b1;
        response_payload.raw_inst = {16'b0, response_half};
        response_payload.inst = expanded;
        if (compressed_illegal)
          response_payload.exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
      end else if (response_half[4:0] == 5'b11111) begin
        response_payload.raw_inst = {16'b0, response_half};
        response_payload.exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
      end else begin
        save_low = 1'b1;
        response_push = 1'b0;
      end
    end
  end
  assign response_fault = response_payload.exception.valid;

  // Credit for the next request is calculated after the old response and pop.
  // Keep the PMA query independent of the combinational permission reply.
  assign count_after_response = fifo_count_q + {1'b0, response_push} - {1'b0, pop};
  assign pma_valid = !rst && !redirect_valid && count_after_response < 2'd2 &&
                     (state_q == IF_REQ || (state_q == IF_WAIT && rsp_fire && !response_fault));
  assign pma = '{addr: fetch_addr_q, size: 2'd1, kind: PMA_FETCH};
  assign req_valid = pma_valid && pma_allow;
  assign req = '{addr: fetch_addr_q, size: 2'd1, instr: 1'b1, default: '0};
  assign req_fire = req_valid && req_ready;

  // A failed lookahead in IF_WAIT is retried in IF_REQ after the old response
  // updates the partial instruction. Never enqueue two entries on one edge.
  assign pma_fault = state_q == IF_REQ && pma_valid && !pma_allow;
  assign push = !redirect_valid && (response_push || pma_fault);
  assign push_payload = pma_fault ? access_fault(fetch_addr_q, half_valid_q) : response_payload;

  always_ff @(posedge clk) begin
    if (rst || redirect_valid) begin
      fetch_addr_q <= rst ? RESET_PC : redirect_pc;
      half_valid_q <= 1'b0;
      fifo_count_q <= 2'd0;
      rd_q <= 1'b0;
      wr_q <= 1'b0;
      if (!rst && (state_q == IF_WAIT || state_q == IF_DRAIN) && !rsp_fire)
        state_q <= IF_DRAIN;
      else
        state_q <= IF_REQ;
    end else begin
      if (req_fire) begin
        req_addr_q <= fetch_addr_q;
        fetch_addr_q <= fetch_addr_q + 32'd2;
      end
      if (push) begin
        fifo_q[wr_q] <= push_payload;
        wr_q <= !wr_q;
      end
      if (pop) rd_q <= !rd_q;
      fifo_count_q <= fifo_count_q + {1'b0, push} - {1'b0, pop};

      case (state_q)
        IF_REQ: begin
          if (pma_fault) begin
            half_valid_q <= 1'b0;
            state_q <= IF_FAULT;
          end else if (req_fire) state_q <= IF_WAIT;
        end
        IF_WAIT: if (rsp_fire) begin
          half_valid_q <= save_low;
          if (save_low) half_data_q <= response_half;
          if (response_fault) state_q <= IF_FAULT;
          else if (!req_fire) state_q <= IF_REQ;
        end
        IF_DRAIN: if (rsp_fire) state_q <= IF_REQ;
        IF_FAULT: begin end
        default: state_q <= IF_REQ;
      endcase
    end
  end

`ifndef SYNTHESIS
  assert property (@(posedge clk) rst |-> !(req_valid || rsp_ready || out_valid || pma_valid))
    else $fatal(1, "IFU handshake or PMA query during reset");
  assert property (@(posedge clk) disable iff (rst)
    (3'(fifo_count_q) + 3'(state_q == IF_WAIT)) <= 3'd2)
    else $fatal(1, "IFU FIFO capacity reservation violated");
  assert property (@(posedge clk) disable iff (rst)
    redirect_valid |-> !(out_valid || req_valid || pma_valid || push))
    else $fatal(1, "IFU issued or queued work during redirect");
  assert property (@(posedge clk) disable iff (rst)
    redirect_valid |-> !redirect_pc[0])
    else $fatal(1, "IFU redirect target must be halfword aligned");
  assert property (@(posedge clk) disable iff (rst)
    out_valid && !out_ready |=> redirect_valid || (out_valid && $stable(out_payload)))
    else $fatal(1, "IFU changed a stalled output");
  assert property (@(posedge clk) disable iff (rst)
    req_valid && !req_ready |=> redirect_valid || (req_valid && $stable(req)))
    else $fatal(1, "IFU changed a stalled request without redirect");
  assert property (@(posedge clk) disable iff (rst)
    state_q == IF_FAULT |-> !(req_valid || pma_valid || push))
    else $fatal(1, "IFU fetched again before redirecting from a fault");
`endif
endmodule
