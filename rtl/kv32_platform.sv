// Integrate the core, PMA, machine interrupts and local MMIO; retain the native external RAM interface.
//
// External RAM reset contract (specification §2.2): reset the ram_* interface with
// the same reset as this platform. During and after reset, it must not present
// responses to requests accepted before reset. The platform masks ram_rsp_valid
// during rst and when pending_q is 0, but once a new RAM request is issued after
// reset, a late old response is indistinguishable from a new one (no transaction
// IDs). RAM/bridges that do not meet this contract must discard pre-reset responses externally.
//
// TRACE_EN=0 disables verification event payloads (trace stays zero) for synthesis integrations without trace.
module kv32_platform #(
  parameter bit TRACE_EN = 1'b1
) (
  input logic clk, rst, irq_meip,
  output logic ram_req_valid,
  input logic ram_req_ready,
  output kv32_pkg::mem_req_t ram_req,
  input logic ram_rsp_valid,
  output logic ram_rsp_ready,
  input kv32_pkg::mem_rsp_t ram_rsp,
  output logic mon_req_valid, mon_req_ready,
  output kv32_pkg::mem_req_t mon_req,
  output logic mon_rsp_valid, mon_rsp_ready,
  output kv32_pkg::mem_rsp_t mon_rsp,
  output logic uart_tx,
  output logic event_valid,
  output kv32_pkg::trace_t trace
);
  import kv32_pkg::*;
  logic req_valid, req_ready, rsp_valid, rsp_ready;
  mem_req_t req;
  mem_rsp_t rsp;
  pma_req_t pma;
  logic pma_valid, pma_allow;
  logic irq_msip, irq_mtip;
  logic mmio_req_valid, mmio_req_ready, mmio_rsp_valid, mmio_rsp_ready;
  mem_rsp_t mmio_rsp;
  logic pending_q, pending_ram_q, route_ram;
  logic [32:0] ram_end;

  assign ram_end = {1'b0, RAM_BASE} + {1'b0, RAM_BYTES};
  assign route_ram = (req.addr >= RAM_BASE) && ({1'b0, req.addr} < ram_end);
  assign req_ready = !rst && !pending_q && (route_ram ? ram_req_ready : mmio_req_ready);
  assign ram_req_valid = !rst && !pending_q && req_valid && route_ram;
  assign ram_req = req;
  assign mmio_req_valid = !rst && !pending_q && req_valid && !route_ram;
  assign rsp_valid = !rst && pending_q && (pending_ram_q ? ram_rsp_valid : mmio_rsp_valid);
  assign rsp = pending_q ? (pending_ram_q ? ram_rsp : mmio_rsp) : mem_rsp_t'('0);
  assign ram_rsp_ready = !rst && pending_q && pending_ram_q && rsp_ready;
  assign mmio_rsp_ready = !rst && pending_q && !pending_ram_q && rsp_ready;

  assign mon_req_valid = req_valid;
  assign mon_req_ready = req_ready;
  assign mon_req = req;
  assign mon_rsp_valid = rsp_valid;
  assign mon_rsp_ready = rsp_ready;
  assign mon_rsp = rsp;

  kv32_core #(.TRACE_EN(TRACE_EN)) core (
    .clk, .rst, .irq_msip, .irq_mtip, .irq_meip,
    .req_valid, .req_ready, .req, .rsp_valid, .rsp_ready, .rsp,
    .pma_valid, .pma, .pma_allow, .event_valid, .trace
  );
  kv32_pma pma_check (.valid(pma_valid), .query(pma), .allow(pma_allow));
  kv32_mmio mmio (
    .clk, .rst, .req_valid(mmio_req_valid), .req_ready(mmio_req_ready), .req,
    .rsp_valid(mmio_rsp_valid), .rsp_ready(mmio_rsp_ready), .rsp(mmio_rsp),
    .irq_msip, .irq_mtip, .uart_tx
  );

  // Latch the route when a request is accepted; do not select the response source from later request payloads.
  always_ff @(posedge clk) begin
    if (rst) begin
      pending_q <= 1'b0;
      pending_ram_q <= 1'b0;
    end else begin
      if (req_valid && req_ready) begin
        pending_q <= 1'b1;
        pending_ram_q <= route_ram;
      end else if (rsp_valid && rsp_ready) begin
        pending_q <= 1'b0;
      end
    end
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (!rst) begin
      assert (!(ram_req_valid && mmio_req_valid))
        else $fatal(1, "A single request must not be sent to two targets");
      assert (!(ram_rsp_ready && mmio_rsp_ready))
        else $fatal(1, "A single response handshake must not consume responses from both targets");
      assert (!req_valid || !pending_q)
        else $fatal(1, "A new request must not start before the previous transaction completes");
      assert (!ram_rsp_valid || (pending_q && pending_ram_q))
        else $fatal(1, "RAM returned a response without a matching request");
      assert (!mmio_rsp_valid || (pending_q && !pending_ram_q))
        else $fatal(1, "MMIO returned a response without a matching request");
    end
  end
`endif
endmodule
