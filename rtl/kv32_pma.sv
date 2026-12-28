module kv32_pma (
  input  logic valid,
  input  kv32_pkg::pma_req_t query,
  output logic allow
);
  import kv32_pkg::*;
  logic [32:0] address_end, ram_end;
  logic [32:0] width_bytes;
  logic size_valid, kind_valid, aligned, ram_allow, mmio_allow;

  always_comb begin
    width_bytes = 33'd1 << query.size;
    size_valid = query.size <= 2'd2;
    aligned = (query.size == 2'd0)
           || ((query.size == 2'd1) && !query.addr[0])
           || ((query.size == 2'd2) && (query.addr[1:0] == 2'b00));
    kind_valid = 1'b0;
    case (query.kind)
      PMA_LOAD, PMA_STORE: kind_valid = 1'b1;
      PMA_FETCH: kind_valid = query.size == 2'd1;
      PMA_LR, PMA_SC, PMA_AMO: kind_valid = query.size == 2'd2;
      default: kind_valid = 1'b0;
    endcase
    address_end = {1'b0, query.addr} + width_bytes;
    ram_end = {1'b0, RAM_BASE} + {1'b0, RAM_BYTES};
    ram_allow = kind_valid && (query.addr >= RAM_BASE) && (address_end <= ram_end);
    mmio_allow = 1'b0;
    case (query.addr)
      MSIP_ADDR, MTIMECMP_ADDR, MTIMECMP_ADDR + 32'd4,
      MTIME_ADDR, MTIME_ADDR + 32'd4:
        mmio_allow = (query.size == 2'd2)
                  && ((query.kind == PMA_LOAD) || (query.kind == PMA_STORE));
      UART_TX_ADDR:
        mmio_allow = (query.kind == PMA_STORE)
                  && ((query.size == 2'd0) || (query.size == 2'd2));
      UART_STATUS_ADDR:
        mmio_allow = (query.kind == PMA_LOAD) && (query.size == 2'd2);
      default: begin end
    endcase
    allow = valid && size_valid && aligned && (ram_allow || mmio_allow);
  end
endmodule
