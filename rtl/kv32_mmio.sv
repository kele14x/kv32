module kv32_mmio (
  input  logic clk,
  input  logic rst,
  input  logic req_valid,
  output logic req_ready,
  input  kv32_pkg::mem_req_t req,
  output logic rsp_valid,
  input  logic rsp_ready,
  output kv32_pkg::mem_rsp_t rsp,
  output logic irq_msip,
  output logic irq_mtip,
  output logic uart_tx
);
  import kv32_pkg::*;

  localparam int unsigned UART_COUNT_W = (UART_DIV > 32'd1) ? $clog2(UART_DIV) : 1;
  localparam logic [UART_COUNT_W-1:0] UART_LAST_COUNT = UART_COUNT_W'(UART_DIV - 32'd1);

  typedef enum logic [2:0] {
    REG_MSIP, REG_MTIMECMP_LO, REG_MTIMECMP_HI, REG_MTIME_LO,
    REG_MTIME_HI, REG_UART_TX, REG_UART_STATUS, REG_INVALID
  } reg_sel_t;

  reg_sel_t selected, selected_q;
  logic pending, write_q;
  logic [31:0] wdata_q;
  mem_rsp_t rsp_q;
  logic word_access, access_legal, tx_access;
  logic [31:0] read_data;
  logic msip;
  logic [63:0] mtime, mtimecmp;
  logic uart_busy;
  logic [7:0] uart_data;
  logic [3:0] uart_bit;
  logic [UART_COUNT_W-1:0] uart_count;

  assign req_ready = !rst && !pending && !(tx_access && uart_busy);
  assign rsp_valid = !rst && pending;
  assign rsp = rsp_q;
  assign irq_msip = msip;
  assign irq_mtip = mtime >= mtimecmp;

  always_comb begin
    word_access = (req.size == 2'd2) && (req.addr[1:0] == 2'b00)
               && (req.wstrb == (req.write ? 4'hf : 4'h0));
    selected = REG_INVALID;
    access_legal = 1'b0;
    read_data = 32'b0;
    case (req.addr)
      MSIP_ADDR: begin
        selected = REG_MSIP;
        access_legal = word_access;
        read_data = {31'b0, msip};
      end
      MTIMECMP_ADDR: begin
        selected = REG_MTIMECMP_LO;
        access_legal = word_access;
        read_data = mtimecmp[31:0];
      end
      MTIMECMP_ADDR + 32'd4: begin
        selected = REG_MTIMECMP_HI;
        access_legal = word_access;
        read_data = mtimecmp[63:32];
      end
      MTIME_ADDR: begin
        selected = REG_MTIME_LO;
        access_legal = word_access;
        read_data = mtime[31:0];
      end
      MTIME_ADDR + 32'd4: begin
        selected = REG_MTIME_HI;
        access_legal = word_access;
        read_data = mtime[63:32];
      end
      UART_TX_ADDR: begin
        selected = REG_UART_TX;
        access_legal = req.write
                    && (((req.size == 2'd0) && (req.wstrb == 4'h1)) || word_access);
      end
      UART_STATUS_ADDR: begin
        selected = REG_UART_STATUS;
        access_legal = !req.write && word_access;
        read_data = {31'b0, !uart_busy};
      end
      default: begin end
    endcase
    access_legal = access_legal && !req.instr;
    tx_access = access_legal && (selected == REG_UART_TX);
  end

  always_ff @(posedge clk) begin
    if (rst) begin
      pending <= 1'b0;
      selected_q <= REG_INVALID;
      write_q <= 1'b0;
      wdata_q <= 32'b0;
      rsp_q <= '0;
      msip <= 1'b0;
      mtime <= 64'b0;
      mtimecmp <= 64'hffffffffffffffff;
      uart_busy <= 1'b0;
      uart_data <= 8'b0;
      uart_bit <= 4'b0;
      uart_count <= '0;
      uart_tx <= 1'b1;
    end else begin
      mtime <= mtime + 64'd1;

      if (uart_busy) begin
        if (uart_count == UART_LAST_COUNT) begin
          uart_count <= '0;
          if (uart_bit == 4'd9) begin
            uart_busy <= 1'b0;
            uart_tx <= 1'b1;
          end else begin
            uart_bit <= uart_bit + 4'd1;
            if (uart_bit == 4'd8) begin
              uart_tx <= 1'b1;
            end else begin
              uart_tx <= uart_data[0];
              uart_data <= {1'b0, uart_data[7:1]};
            end
          end
        end else begin
          uart_count <= uart_count + UART_COUNT_W'(1);
        end
      end

      if (req_valid && req_ready) begin
        pending <= 1'b1;
        selected_q <= selected;
        write_q <= req.write;
        wdata_q <= req.wdata;
        // Latch PREEDGE register values on the request acceptance edge; rsp_valid first
        // becomes 1 after that edge, so the earliest handshake is on the next edge.
        // The snapshot excludes that edge's mtime increment and stays stable under response backpressure.
        rsp_q <= '{rdata: (access_legal && !req.write) ? read_data : 32'b0,
                   error: !access_legal};
      end else if (rsp_valid && rsp_ready) begin
        pending <= 1'b0;
        if (!rsp_q.error && write_q) begin
          case (selected_q)
            REG_MSIP: msip <= wdata_q[0];
            REG_MTIMECMP_LO: mtimecmp <= {mtimecmp[63:32], wdata_q};
            REG_MTIMECMP_HI: mtimecmp <= {wdata_q, mtimecmp[31:0]};
            REG_MTIME_LO: mtime <= {mtime[63:32], wdata_q};
            REG_MTIME_HI: mtime <= {wdata_q, mtime[31:0]};
            REG_UART_TX: begin
              uart_busy <= 1'b1;
              uart_data <= wdata_q[7:0];
              uart_bit <= 4'b0;
              uart_count <= '0;
              uart_tx <= 1'b0;
            end
            default: begin end
          endcase
        end
      end
    end
  end
endmodule
