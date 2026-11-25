// Checkpoint A platform: RAM only. MMIO decoding is added at checkpoint D.
module kv32_pma (
  input  logic valid,
  input  kv32_pkg::pma_req_t query,
  output logic allow
);
  import kv32_pkg::*;
  logic [32:0] address_end, ram_end;
  logic [32:0] width_bytes;
  logic size_valid, kind_valid, aligned;

  always_comb begin
    width_bytes = 33'd1 << query.size;
    size_valid = query.size <= 2'd2;
    aligned = (query.size == 2'd0)
           || ((query.size == 2'd1) && !query.addr[0])
           || ((query.size == 2'd2) && (query.addr[1:0] == 2'b00));
    kind_valid = 1'b0;
    case (query.kind)
      PMA_LOAD, PMA_STORE: kind_valid = 1'b1;
      PMA_FETCH, PMA_LR, PMA_SC, PMA_AMO: kind_valid = query.size == 2'd2;
      default: kind_valid = 1'b0;
    endcase
    address_end = {1'b0, query.addr} + width_bytes;
    ram_end = {1'b0, RAM_BASE} + {1'b0, RAM_BYTES};
    allow = valid && size_valid && kind_valid && aligned
         && (query.addr >= RAM_BASE) && (address_end <= ram_end);
  end
endmodule
