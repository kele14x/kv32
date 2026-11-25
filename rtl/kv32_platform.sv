// 统一核心、PMA、机器中断与本地 MMIO；RAM 保留原生外部接口。
module kv32_platform (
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

  kv32_core core (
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

  // 接受请求后锁存路由，不能依赖后续请求载荷选择响应来源。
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
        else $fatal(1, "单个请求不得发送到两个目标");
      assert (!(ram_rsp_ready && mmio_rsp_ready))
        else $fatal(1, "单个响应不得同时消费两个目标");
      assert (!req_valid || !pending_q)
        else $fatal(1, "前一事务尚未完成时不得发起新请求");
      assert (!ram_rsp_valid || (pending_q && pending_ram_q))
        else $fatal(1, "RAM 返回无对应请求的响应");
      assert (!mmio_rsp_valid || (pending_q && !pending_ram_q))
        else $fatal(1, "MMIO 返回无对应请求的响应");
    end
  end
`endif
endmodule
