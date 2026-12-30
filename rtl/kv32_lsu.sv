module kv32_lsu (
  input  logic clk,
  input  logic rst,
  input  logic reservation_clear,
  input  logic cmd_valid,
  output logic cmd_ready,
  input  kv32_pkg::lsu_desc_t cmd_payload,
  output logic result_valid,
  input  logic result_ready,
  output kv32_pkg::lsu_result_t result_payload,
  output logic pma_valid,
  output kv32_pkg::pma_req_t pma,
  input  logic pma_allow,
  output logic req_valid,
  input  logic req_ready,
  output kv32_pkg::mem_req_t req,
  input  logic rsp_valid,
  output logic rsp_ready,
  input  kv32_pkg::mem_rsp_t rsp,
  output logic atomic_lock
);
  import kv32_pkg::*;

  typedef enum logic [2:0] {
    LSU_IDLE, LSU_CHECK, LSU_REQ, LSU_WAIT, LSU_AMO_WR_REQ, LSU_AMO_WR_WAIT
  } state_t;
  state_t state_q;
  lsu_desc_t op_q;
  logic reservation_valid_q;
  logic [29:0] reservation_addr_q;
  logic [31:0] amo_old_q, amo_new;
  logic is_read, is_amo, is_sc, is_store, is_atomic, aligned, reservation_match;
  logic [4:0] lane_shift;
  logic [3:0] lane_mask;
  logic [31:0] shifted_read, load_data, store_data;
  logic cmd_fire, req_fire, rsp_fire, result_fire, consume_sc, overlap_write;
  // Commit already serializes accesses for every aq/rl combination.
  logic [1:0] unused_ordering;
  assign unused_ordering = {op_q.aq, op_q.rl};

  assign is_read = op_q.kind == PMA_LOAD || op_q.kind == PMA_LR;
  assign is_store = op_q.kind == PMA_STORE;
  assign is_sc = op_q.kind == PMA_SC;
  assign is_amo = op_q.kind == PMA_AMO;
  assign is_atomic = op_q.kind == PMA_LR || is_sc || is_amo;
  assign aligned = (!is_atomic || op_q.size == 2'd2) &&
                   ((op_q.size == 2'd0) ||
                    (op_q.size == 2'd1 && !op_q.addr[0]) ||
                    (op_q.size == 2'd2 && op_q.addr[1:0] == 2'b00));
  assign reservation_match = reservation_valid_q && reservation_addr_q == op_q.addr[31:2];

  assign cmd_ready = !rst && state_q == LSU_IDLE;
  assign cmd_fire = cmd_valid && cmd_ready;
  assign pma_valid = !rst && state_q == LSU_CHECK && aligned;
  assign pma = '{addr: op_q.addr, size: op_q.size, kind: op_q.kind};
  assign consume_sc = pma_valid && pma_allow && is_sc;

  assign req_valid = !rst && (state_q == LSU_REQ || state_q == LSU_AMO_WR_REQ);
  assign req_fire = req_valid && req_ready;
  // The response slot was reserved when the command was accepted. In particular,
  // AMO read completion must not depend on a grant for the next (write) request.
  assign rsp_ready = !rst && (state_q == LSU_WAIT || state_q == LSU_AMO_WR_WAIT);
  assign rsp_fire = rsp_valid && rsp_ready;
  assign atomic_lock = is_amo && (req_valid || rsp_ready);
  assign result_fire = result_valid && result_ready;
  assign overlap_write = rsp_fire && !rsp.error && reservation_match &&
                         ((state_q == LSU_WAIT && is_store) || state_q == LSU_AMO_WR_WAIT);

  assign lane_shift = {op_q.addr[1:0], 3'b000};
  assign store_data = op_q.store_data << lane_shift;
  assign shifted_read = rsp.rdata >> lane_shift;

  always_comb begin
    case (op_q.size)
      2'd0: begin
        lane_mask = 4'b0001 << op_q.addr[1:0];
        load_data = {{24{!op_q.is_unsigned && shifted_read[7]}}, shifted_read[7:0]};
      end
      2'd1: begin
        lane_mask = 4'b0011 << op_q.addr[1:0];
        load_data = {{16{!op_q.is_unsigned && shifted_read[15]}}, shifted_read[15:0]};
      end
      default: begin
        lane_mask = 4'b1111;
        load_data = shifted_read;
      end
    endcase
  end

  always_comb begin
    case (op_q.amo_op)
      AMO_SWAP: amo_new = op_q.store_data;
      AMO_ADD:  amo_new = amo_old_q + op_q.store_data;
      AMO_XOR:  amo_new = amo_old_q ^ op_q.store_data;
      AMO_AND:  amo_new = amo_old_q & op_q.store_data;
      AMO_OR:   amo_new = amo_old_q | op_q.store_data;
      AMO_MIN:  amo_new = $signed(amo_old_q) < $signed(op_q.store_data) ? amo_old_q : op_q.store_data;
      AMO_MAX:  amo_new = $signed(amo_old_q) > $signed(op_q.store_data) ? amo_old_q : op_q.store_data;
      AMO_MINU: amo_new = amo_old_q < op_q.store_data ? amo_old_q : op_q.store_data;
      AMO_MAXU: amo_new = amo_old_q > op_q.store_data ? amo_old_q : op_q.store_data;
      default:  amo_new = '0;
    endcase
  end

  always_comb begin
    req = '{addr: op_q.addr, size: op_q.size, default: '0};
    if (state_q == LSU_AMO_WR_REQ) begin
      req.write = 1'b1;
      req.wstrb = 4'hf;
      req.wdata = amo_new;
    end else if (is_store || is_sc) begin
      req.write = 1'b1;
      req.wstrb = lane_mask;
      req.wdata = store_data;
    end
  end

  always_comb begin
    result_valid = 1'b0;
    result_payload = '0;
    if (!rst) begin
      if (state_q == LSU_CHECK) begin
        if (!aligned || !pma_allow) begin
          result_valid = 1'b1;
          result_payload.exception = '{valid: 1'b1,
            cause: !aligned ? (is_read ? 4'd4 : 4'd6) : (is_read ? 4'd5 : 4'd7),
            tval: op_q.addr};
        end else if (is_sc && !reservation_match) begin
          result_valid = 1'b1;
          result_payload.data = 32'd1;
        end
      end else if (rsp_fire && (state_q == LSU_AMO_WR_WAIT || !is_amo || rsp.error)) begin
        // Commit is always ready: the final response and result transfer on the
        // very same edge. A successful AMO read never publishes a result.
        result_valid = 1'b1;
        if (rsp.error) begin
          result_payload.exception = '{valid: 1'b1, cause: is_read ? 4'd5 : 4'd7,
                                       tval: op_q.addr};
        end else if (is_amo) begin
          result_payload.data = amo_old_q;
          result_payload.mem = '{rmask: 4'hf, wmask: 4'hf, rdata: amo_old_q, wdata: amo_new};
        end else if (is_read) begin
          result_payload.data = load_data;
          result_payload.mem.rmask = lane_mask;
          // RAM may return the entire word. Only requested lanes are architectural.
          for (int lane = 0; lane < 4; lane++) begin
            if (lane_mask[lane]) result_payload.mem.rdata[8*lane +: 8] = rsp.rdata[8*lane +: 8];
          end
        end else begin
          result_payload.mem.wmask = lane_mask;
          for (int lane = 0; lane < 4; lane++) begin
            if (lane_mask[lane]) result_payload.mem.wdata[8*lane +: 8] = store_data[8*lane +: 8];
          end
        end
      end
    end
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      state_q <= LSU_IDLE;
      reservation_valid_q <= 1'b0;
    end else begin
      case (state_q)
        LSU_IDLE: if (cmd_fire) begin
          op_q <= cmd_payload;
          state_q <= LSU_CHECK;
        end
        LSU_CHECK: state_q <= result_valid ? LSU_IDLE : LSU_REQ;
        LSU_REQ: if (req_fire) state_q <= LSU_WAIT;
        LSU_WAIT: if (rsp_fire) begin
          if (is_amo && !rsp.error) begin
            amo_old_q <= rsp.rdata;
            state_q <= LSU_AMO_WR_REQ;
          end else state_q <= LSU_IDLE;
        end
        LSU_AMO_WR_REQ: if (req_fire) state_q <= LSU_AMO_WR_WAIT;
        LSU_AMO_WR_WAIT: if (rsp_fire) state_q <= LSU_IDLE;
        default: state_q <= LSU_IDLE;
      endcase

      if (reservation_clear || consume_sc || overlap_write) begin
        reservation_valid_q <= 1'b0;
      end else if (result_fire && !result_payload.exception.valid && op_q.kind == PMA_LR) begin
        reservation_valid_q <= 1'b1;
        reservation_addr_q <= op_q.addr[31:2];
      end
    end
  end

`ifndef SYNTHESIS
  logic sim_busy_q, sim_pending_q, sim_authorized_q, sim_amo_active_q, sim_amo_read_ok_q;
  logic sim_check_q, sim_sc_checked_q, sim_sc_match_q, sim_stalled_q;
  logic sim_reserved_q, sim_aligned;
  logic [29:0] sim_reserved_addr_q;
  logic [1:0] sim_requests_q;
  mem_req_t sim_req_q;
  lsu_desc_t sim_op_q;
  logic [31:0] sim_old_q;

  assign sim_aligned = sim_op_q.size <= 2 &&
    (sim_op_q.kind inside {PMA_LOAD, PMA_STORE} || sim_op_q.size == 2) &&
    ((32'(sim_op_q.addr[1:0]) & ((32'd1 << sim_op_q.size) - 1)) == 0);

  always_ff @(posedge clk) begin
    if (rst) begin
      sim_busy_q <= 1'b0;
      sim_pending_q <= 1'b0;
      sim_authorized_q <= 1'b0;
      sim_amo_active_q <= 1'b0;
      sim_amo_read_ok_q <= 1'b0;
      sim_check_q <= 1'b0;
      sim_sc_checked_q <= 1'b0;
      sim_sc_match_q <= 1'b0;
      sim_stalled_q <= 1'b0;
      sim_reserved_q <= 1'b0;
      sim_requests_q <= '0;
      assert (!(cmd_ready || result_valid || pma_valid || req_valid || rsp_ready || atomic_lock))
        else $fatal(1, "LSU activity during reset");
    end else begin
      assert (result_ready) else $fatal(1, "Commit must always accept LSU results outside reset");
      assert (cmd_ready == !sim_busy_q && rsp_ready == sim_pending_q && !(req_fire && rsp_fire))
        else $fatal(1, "LSU command/response capacity disagrees with handshake history");
      assert (!rsp_valid || sim_pending_q) else $fatal(1, "LSU received an orphan response");
      assert (!sim_busy_q || op_q == sim_op_q)
        else $fatal(1, "LSU changed its command snapshot before completion");
      assert (!sim_stalled_q || (req_valid && req == sim_req_q))
        else $fatal(1, "LSU changed a stalled request");
      assert (atomic_lock == sim_amo_active_q)
        else $fatal(1, "LSU lock must span the authorized AMO through its terminal response edge");
      assert (reservation_valid_q == sim_reserved_q &&
              (!sim_reserved_q || reservation_addr_q == sim_reserved_addr_q))
        else $fatal(1, "LSU reservation did not update on the qualifying edge");

      sim_check_q <= cmd_fire;
      assert (pma_valid == (sim_check_q && sim_aligned))
        else $fatal(1, "LSU PMA query must follow command acceptance and pass alignment first");
      if (pma_valid) begin
        assert (pma == pma_req_t'{addr: sim_op_q.addr, size: sim_op_q.size, kind: sim_op_q.kind})
          else $fatal(1, "LSU PMA query changed the original transfer");
      end
      if (sim_check_q && (!sim_aligned || !pma_allow)) begin
        assert (result_fire && result_payload.exception.valid && !req_valid && !atomic_lock &&
                result_payload.exception.cause ==
                  ((sim_op_q.kind inside {PMA_LOAD, PMA_LR} ? 4'd4 : 4'd6) + 4'(sim_aligned)))
          else $fatal(1, "Local LSU fault did not complete with alignment priority and no bus activity");
      end
      sim_stalled_q <= req_valid && !req_ready;
      if (req_valid) sim_req_q <= req;
      if (cmd_fire) begin
        assert (cmd_payload.kind inside {PMA_LOAD, PMA_STORE, PMA_LR, PMA_SC, PMA_AMO})
          else $fatal(1, "Non-data command sent to LSU");
        sim_op_q <= cmd_payload;
        sim_busy_q <= 1'b1;
        sim_authorized_q <= 1'b0;
        sim_amo_read_ok_q <= 1'b0;
        sim_sc_checked_q <= 1'b0;
        sim_requests_q <= '0;
      end
      if (pma_valid && pma_allow) begin
        assert (sim_busy_q && !sim_authorized_q && sim_requests_q == 0)
          else $fatal(1, "LSU PMA preflight repeated or ran without a new command");
        sim_authorized_q <= 1'b1;
        sim_amo_active_q <= sim_op_q.kind == PMA_AMO;
        if (sim_op_q.kind == PMA_SC) begin
          sim_sc_checked_q <= 1'b1;
          sim_sc_match_q <= sim_reserved_q && sim_reserved_addr_q == sim_op_q.addr[31:2];
          sim_reserved_q <= 1'b0;
          if (!(sim_reserved_q && sim_reserved_addr_q == sim_op_q.addr[31:2])) begin
            assert (result_fire && !result_payload.exception.valid && result_payload.data == 1)
              else $fatal(1, "Unmatched SC must return immediately");
          end
        end
      end
      if (req_valid) begin
        assert (sim_busy_q && sim_authorized_q && !sim_pending_q && !req.instr &&
                req.addr == sim_op_q.addr && req.size == sim_op_q.size &&
                req.write == (sim_op_q.kind == PMA_STORE || sim_op_q.kind == PMA_SC || sim_amo_read_ok_q) &&
                req.wstrb == (req.write ? lane_mask : 4'h0))
          else $fatal(1, "LSU request has no authorization or an invalid address/phase/lane");
        assert (sim_requests_q == (sim_amo_read_ok_q ? 2'd1 : 2'd0))
          else $fatal(1, "Duplicate LSU request or AMO write without a successful read");
        if (sim_op_q.kind == PMA_SC) begin
          assert (sim_sc_checked_q && sim_sc_match_q && !reservation_valid_q &&
                  req.write && req.size == 2'd2 && req.wstrb == 4'hf &&
                  req.wdata == sim_op_q.store_data)
            else $fatal(1, "SC must use the pre-consumption match exactly once");
        end
        if (sim_amo_read_ok_q) begin
          assert (sim_op_q.kind == PMA_AMO && req.size == 2'd2 && req.wstrb == 4'hf &&
                  amo_old_q == sim_old_q && req.wdata == amo_new)
            else $fatal(1, "AMO write must use its saved address, operand and read data");
        end
      end
      if (req_fire) begin
        sim_pending_q <= 1'b1;
        sim_requests_q <= sim_requests_q + 2'd1;
      end
      if (rsp_fire) begin
        sim_pending_q <= 1'b0;
        if (sim_op_q.kind == PMA_AMO && !sim_amo_read_ok_q && !rsp.error) begin
          assert (!result_valid && atomic_lock) else $fatal(1, "AMO completed or unlocked on its read edge");
          sim_amo_read_ok_q <= 1'b1;
          sim_old_q <= rsp.rdata;
        end else begin
          assert (result_fire && result_payload.exception.valid == rsp.error)
            else $fatal(1, "Final LSU response must complete on the same edge, with its error status");
          if (rsp.error) begin
            assert (result_payload.exception.cause ==
                    ((sim_op_q.kind == PMA_LOAD || sim_op_q.kind == PMA_LR) ? 4'd5 : 4'd7))
              else $fatal(1, "Incorrect LSU response fault cause");
          end else if (sim_op_q.kind == PMA_LR) begin
            assert (sim_requests_q == 1 && result_payload.data == rsp.rdata &&
                    result_payload.mem == mem_effect_t'{rmask: 4'hf, wmask: 4'h0,
                                                        rdata: rsp.rdata, wdata: '0})
              else $fatal(1, "LR completion must report exactly one successful word read");
            sim_reserved_q <= 1'b1;
            sim_reserved_addr_q <= sim_op_q.addr[31:2];
          end else if (sim_op_q.kind == PMA_SC) begin
            assert (sim_requests_q == 1 && sim_sc_match_q && result_payload.data == 0 &&
                    result_payload.mem == mem_effect_t'{rmask: 4'h0, wmask: 4'hf,
                                                        rdata: '0, wdata: sim_op_q.store_data})
              else $fatal(1, "SC status zero requires exactly one matching successful write");
          end else if (sim_op_q.kind == PMA_AMO) begin
            assert (sim_requests_q == 2 && sim_amo_read_ok_q && result_payload.data == sim_old_q &&
                    result_payload.mem == mem_effect_t'{rmask: 4'hf, wmask: 4'hf,
                                                        rdata: sim_old_q, wdata: sim_req_q.wdata})
              else $fatal(1, "AMO completion requires both successful phases and the old word");
          end
          if (!rsp.error && sim_req_q.write && sim_reserved_addr_q == sim_req_q.addr[31:2])
            sim_reserved_q <= 1'b0;
        end
      end
      if (result_fire) begin
        assert (sim_busy_q && (rsp_fire || (!sim_pending_q && sim_requests_q == 0)))
          else $fatal(1, "Orphan or repeated LSU result");
        if (result_payload.exception.valid) begin
          assert (result_payload.exception.tval == sim_op_q.addr && result_payload.mem == '0 &&
                  result_payload.data == '0)
            else $fatal(1, "LSU exception reported the wrong address or a successful effect");
        end else if (!rsp_fire) begin
          assert (sim_op_q.kind == PMA_SC && pma_valid && pma_allow &&
                  !(sim_reserved_q && sim_reserved_addr_q == sim_op_q.addr[31:2]) &&
                  result_payload.data == 1 && result_payload.mem == '0 && !req_valid)
            else $fatal(1, "Only a preflighted, unmatched SC can complete without bus traffic");
        end
        sim_busy_q <= 1'b0;
        sim_amo_active_q <= 1'b0;
      end
      if (reservation_clear) sim_reserved_q <= 1'b0;
    end
  end
`endif
endmodule
