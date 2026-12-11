module kv32_mmio_tb;
  import kv32_pkg::*;

  localparam logic [31:0] REGISTER_ADDRS [0:6] = '{
    MSIP_ADDR, MTIMECMP_ADDR, MTIMECMP_ADDR + 32'd4,
    MTIME_ADDR, MTIME_ADDR + 32'd4, UART_TX_ADDR, UART_STATUS_ADDR
  };

  logic clk, rst, req_valid, req_ready, rsp_valid, rsp_ready;
  logic irq_msip, irq_mtip, uart_tx;
  mem_req_t req;
  mem_rsp_t rsp;
  logic [63:0] model_time, model_compare;
  logic model_msip, model_pending, model_uart_busy;
  logic [7:0] model_uart_data;
  int unsigned model_uart_age, cycles, accepted, completed, frames;
  mem_req_t model_req;
  mem_rsp_t model_rsp;

  kv32_mmio dut (.*);

  function automatic mem_req_t word_read(input logic [31:0] addr);
    return '{addr: addr, wdata: 32'b0, wstrb: 4'h0,
             size: 2'd2, write: 1'b0, instr: 1'b0};
  endfunction

  function automatic mem_req_t word_write(input logic [31:0] addr, data);
    return '{addr: addr, wdata: data, wstrb: 4'hf,
             size: 2'd2, write: 1'b1, instr: 1'b0};
  endfunction

  function automatic logic access_ok(input mem_req_t value);
    logic unused_wdata;
    unused_wdata = ^value.wdata;
    if (value.instr) return 1'b0;
    if (value.addr == UART_TX_ADDR) begin
      return value.write
          && (((value.size == 2'd0) && (value.wstrb == 4'h1))
           || ((value.size == 2'd2) && (value.wstrb == 4'hf)
            && (value.addr[1:0] == 2'b00)));
    end
    if ((value.size != 2'd2) || (value.addr[1:0] != 2'b00)) return 1'b0;
    if (value.wstrb != (value.write ? 4'hf : 4'h0)) return 1'b0;
    case (value.addr)
      MSIP_ADDR, MTIMECMP_ADDR, MTIMECMP_ADDR + 32'd4,
      MTIME_ADDR, MTIME_ADDR + 32'd4: return 1'b1;
      UART_STATUS_ADDR: return !value.write;
      default: return 1'b0;
    endcase
  endfunction

  function automatic mem_rsp_t snapshot(input mem_req_t value);
    mem_rsp_t result;
    result = '{rdata: 32'b0, error: !access_ok(value)};
    if (!result.error && !value.write) begin
      case (value.addr)
        MSIP_ADDR: result.rdata = {31'b0, model_msip};
        MTIMECMP_ADDR: result.rdata = model_compare[31:0];
        MTIMECMP_ADDR + 32'd4: result.rdata = model_compare[63:32];
        MTIME_ADDR: result.rdata = model_time[31:0];
        MTIME_ADDR + 32'd4: result.rdata = model_time[63:32];
        UART_STATUS_ADDR: result.rdata = {31'b0, !model_uart_busy};
        default: $fatal(1, "Reference model encountered an undefined successful read");
      endcase
    end
    return result;
  endfunction

  task automatic check_bus;
    logic expected_ready;
    expected_ready = !rst && !model_pending
                  && !(model_uart_busy && access_ok(req) && (req.addr == UART_TX_ADDR));
    if (req_ready !== expected_ready)
      $fatal(1, "Cycle %0d: incorrect req_ready at address %08x", cycles, req.addr);
    if (rsp_valid !== (!rst && model_pending))
      $fatal(1, "Cycle %0d: missing, premature or duplicate response", cycles);
    if (!rst && model_pending && (rsp !== model_rsp))
      $fatal(1, "Cycle %0d: response snapshot/backpressure stability error, got %09x, expected %09x",
             cycles, rsp, model_rsp);
  endtask

  task automatic step;
    logic accept_request, consume_response, expected_tx;
    logic [63:0] preedge_time;
    mem_rsp_t accepted_rsp;
    #5;
    check_bus();
    accept_request = req_valid && req_ready;
    consume_response = rsp_valid && rsp_ready;
    if (accept_request && consume_response)
      $fatal(1, "Request and response must not be accepted on the same edge");
    accepted_rsp = snapshot(req);
    preedge_time = model_time;
    if (rst) begin
      model_time = 64'b0;
      model_compare = 64'hffffffffffffffff;
      model_msip = 1'b0;
      model_pending = 1'b0;
      model_req = '0;
      model_rsp = '0;
      model_uart_busy = 1'b0;
      model_uart_data = 8'b0;
      model_uart_age = 0;
    end else begin
      model_time = preedge_time + 64'd1;
      if (model_uart_busy) begin
        model_uart_age = model_uart_age + 1;
        if (model_uart_age == (32'd10 * UART_DIV)) begin
          model_uart_busy = 1'b0;
          frames = frames + 1;
        end
      end
      if (consume_response) begin
        completed = completed + 1;
        model_pending = 1'b0;
        if (!model_rsp.error && model_req.write) begin
          if (!access_ok(model_req)) $fatal(1, "Illegal transactions must not commit");
          case (model_req.addr)
            MSIP_ADDR: model_msip = model_req.wdata[0];
            MTIMECMP_ADDR: model_compare[31:0] = model_req.wdata;
            MTIMECMP_ADDR + 32'd4: model_compare[63:32] = model_req.wdata;
            MTIME_ADDR: model_time = {preedge_time[63:32], model_req.wdata};
            MTIME_ADDR + 32'd4: model_time = {model_req.wdata, preedge_time[31:0]};
            UART_TX_ADDR: begin
              if (model_uart_busy) $fatal(1, "A UART without a FIFO must not overwrite a character in progress");
              model_uart_busy = 1'b1;
              model_uart_data = model_req.wdata[7:0];
              model_uart_age = 0;
            end
            default: $fatal(1, "Reference model encountered an undefined successful write");
          endcase
        end
      end
      if (accept_request) begin
        accepted = accepted + 1;
        model_pending = 1'b1;
        model_req = req;
        model_rsp = accepted_rsp;
      end
    end
    clk = 1'b1;
    #5;
    clk = 1'b0;
    #1;
    cycles = cycles + 1;
    if (cycles > 100000) $fatal(1, "Direct peripheral test timed out");
    check_bus();
    if (irq_msip !== model_msip) $fatal(1, "Cycle %0d: msip side effect/mask error", cycles);
    if (irq_mtip !== (model_time >= model_compare))
      $fatal(1, "Cycle %0d: mtime/mtimecmp write priority or unsigned comparison error", cycles);
    expected_tx = 1'b1;
    if (model_uart_busy) begin
      if (model_uart_age < UART_DIV) expected_tx = 1'b0;
      else if (model_uart_age < (32'd9 * UART_DIV))
        expected_tx = model_uart_data[3'((model_uart_age / UART_DIV) - 32'd1)];
    end
    if (uart_tx !== expected_tx)
      $fatal(1, "Cycle %0d: incorrect UART level at cycle %0d, got %b, expected %b",
             cycles, model_uart_age, uart_tx, expected_tx);
  endtask

  task automatic reset_device;
    rst = 1'b1;
    req_valid = 1'b1;
    rsp_ready = 1'b1;
    req = word_write(UART_TX_ADDR, 32'h0000005a);
    repeat (2) step();
    rst = 1'b0;
    req_valid = 1'b0;
    rsp_ready = 1'b0;
    req = '0;
    #1;
    check_bus();
    if (rsp !== '0) $fatal(1, "Reset must clear the old response payload");
  endtask

  task automatic begin_request(input mem_req_t value, input logic expected_error);
    req = value;
    req_valid = 1'b1;
    rsp_ready = 1'b0;
    step();
    if (!rsp_valid) $fatal(1, "Request should be accepted immediately and its response presented after that edge");
    if (rsp.error !== expected_error)
      $fatal(1, "Incorrect access legality at address %08x", value.addr);
    req_valid = 1'b0;
    req = '1;
  endtask

  task automatic finish_response;
    rsp_ready = 1'b1;
    step();
    if (rsp_valid) $fatal(1, "A consumed response must not remain");
    rsp_ready = 1'b0;
  endtask

  task automatic transfer(input mem_req_t value, input logic expected_error,
                          input int unsigned hold_cycles = 0);
    begin_request(value, expected_error);
    repeat (hold_cycles) step();
    finish_response();
  endtask

  task automatic read_word(input logic [31:0] addr, expected,
                           input int unsigned hold_cycles = 0);
    begin_request(word_read(addr), 1'b0);
    if (rsp.rdata !== expected)
      $fatal(1, "Address %08x: got %08x, expected PREEDGE value %08x", addr, rsp.rdata, expected);
    repeat (hold_cycles) step();
    finish_response();
  endtask

  task automatic check_registers;
    read_word(MSIP_ADDR, {31'b0, model_msip});
    read_word(MTIMECMP_ADDR, model_compare[31:0]);
    read_word(MTIMECMP_ADDR + 32'd4, model_compare[63:32]);
    read_word(MTIME_ADDR, model_time[31:0], 3);
    read_word(MTIME_ADDR + 32'd4, model_time[63:32], 2);
    read_word(UART_STATUS_ADDR, {31'b0, !model_uart_busy});
  endtask

  initial begin : run_tests
    mem_req_t candidate;
    logic legal_form;
    clk = 1'b0;
    rst = 1'b1;
    req_valid = 1'b0;
    rsp_ready = 1'b0;
    req = '0;
    model_pending = 1'b0;
    model_uart_busy = 1'b0;
    model_time = 64'b0;
    model_compare = 64'hffffffffffffffff;
    model_msip = 1'b0;
    model_req = '0;
    model_rsp = '0;
    model_uart_data = 8'b0;
    model_uart_age = 0;
    cycles = 0;
    accepted = 0;
    completed = 0;
    frames = 0;
    if (UART_DIV == 32'd0) $fatal(1, "UART_DIV must be greater than zero");
    reset_device();
    check_registers();

    req = word_write(MSIP_ADDR, 32'hffffffff);
    req_valid = 1'b1;
    rsp_ready = 1'b1;
    step();
    if (irq_msip || !rsp_valid) $fatal(1, "The request acceptance edge must not commit writes");
    req_valid = 1'b0;
    req = word_write(MSIP_ADDR, 32'b0);
    step();
    rsp_ready = 1'b0;
    read_word(MSIP_ADDR, 32'd1, 5);
    begin_request(word_write(MSIP_ADDR, 32'hfffffffe), 1'b0);
    req = word_write(MSIP_ADDR, 32'd1);
    req_valid = 1'b1;
    repeat (7) step();
    finish_response();
    req_valid = 1'b0;
    step();
    read_word(MSIP_ADDR, 32'd0);
    transfer(word_write(MSIP_ADDR, 32'h80000001), 1'b0, 4);
    read_word(MSIP_ADDR, 32'd1);
    transfer(word_write(MSIP_ADDR, 32'h80000000), 1'b0);
    read_word(MSIP_ADDR, 32'd0);

    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'b0), 1'b0);
    transfer(word_write(MTIME_ADDR, 32'hffffffff), 1'b0, 9);
    if (!irq_mtip) $fatal(1, "An mtime low-half write may assert MTIP only when its response is consumed");
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'd1), 1'b0, 5);
    if (irq_mtip) $fatal(1, "An mtimecmp high-half write may clear MTIP only when its response is consumed");
    transfer(word_write(MTIME_ADDR + 32'd4, 32'd2), 1'b0, 5);
    if (!irq_mtip) $fatal(1, "An mtime high-half write may assert MTIP only when its response is consumed");
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'd2), 1'b0);
    transfer(word_write(MTIMECMP_ADDR, 32'b0), 1'b0, 7);
    if (!irq_mtip) $fatal(1, "An mtimecmp low-half write may assert MTIP only when its response is consumed");
    reset_device();
    check_registers();

    transfer(word_write(MTIME_ADDR + 32'd4, 32'h12345678), 1'b0, 3);
    transfer(word_write(MTIME_ADDR, 32'hffffffff), 1'b0, 7);
    read_word(MTIME_ADDR, 32'hffffffff, 6);
    read_word(MTIME_ADDR + 32'd4, 32'h12345679);
    transfer(word_write(MTIME_ADDR, 32'hfffffffe), 1'b0);
    transfer(word_write(MTIME_ADDR + 32'd4, 32'h80000000), 1'b0);
    read_word(MTIME_ADDR, 32'hffffffff);
    read_word(MTIME_ADDR + 32'd4, 32'h80000001);
    transfer(word_write(MTIME_ADDR + 32'd4, 32'hffffffff), 1'b0);
    transfer(word_write(MTIME_ADDR, 32'hffffffff), 1'b0);
    if (!irq_mtip) $fatal(1, "MTIP must assert immediately when mtime equals mtimecmp");
    read_word(MTIME_ADDR, 32'hffffffff);
    read_word(MTIME_ADDR + 32'd4, 32'b0);
    if (irq_mtip) $fatal(1, "The comparison must be reevaluated after 64-bit mtime overflow");

    transfer(word_write(MTIME_ADDR + 32'd4, 32'h80000000), 1'b0);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'h7fffffff), 1'b0, 5);
    if (!irq_mtip) $fatal(1, "MTIP must use an unsigned comparison");
    read_word(MTIMECMP_ADDR, 32'hffffffff);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'hffffffff), 1'b0);
    if (irq_mtip) $fatal(1, "An mtimecmp high-half write must take effect immediately");
    transfer(word_write(MTIMECMP_ADDR, 32'b0), 1'b0, 4);
    read_word(MTIMECMP_ADDR + 32'd4, 32'hffffffff);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'b0), 1'b0);
    if (!irq_mtip) $fatal(1, "The two mtimecmp halves must not wait for a hidden atomic commit");
    transfer(word_write(MTIMECMP_ADDR, 32'hffffffff), 1'b0);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'hffffffff), 1'b0);
    transfer(word_write(MTIMECMP_ADDR, 32'h13579bdf), 1'b0);
    transfer(word_write(MSIP_ADDR, 32'd1), 1'b0);
    check_registers();

    for (int unsigned index = 0; index < 7; index++) begin
      for (int unsigned width = 0; width < 4; width++) begin
        for (int unsigned writing = 0; writing < 2; writing++) begin
          for (int unsigned strobe = 0; strobe < 16; strobe++) begin
            for (int unsigned fetch = 0; fetch < 2; fetch++) begin
              candidate = '{addr: REGISTER_ADDRS[index], wdata: 32'ha5a55afe,
                            wstrb: 4'(strobe), size: 2'(width),
                            write: 1'(writing), instr: 1'(fetch)};
              legal_form = (fetch == 0)
                        && (((index < 5) && (width == 2)
                          && (((writing == 1) && (strobe == 15))
                           || ((writing == 0) && (strobe == 0))))
                         || ((index == 5) && (writing == 1)
                          && (((width == 0) && (strobe == 1))
                           || ((width == 2) && (strobe == 15))))
                         || ((index == 6) && (writing == 0)
                          && (width == 2) && (strobe == 0)));
              if (!legal_form) transfer(candidate, 1'b1, 1);
            end
          end
        end
      end
      for (int unsigned offset = 1; offset < 4; offset++) begin
        transfer(word_read(REGISTER_ADDRS[index] + offset), 1'b1);
        transfer(word_write(REGISTER_ADDRS[index] + offset, 32'b0), 1'b1);
        candidate = '{addr: REGISTER_ADDRS[index] + offset, wdata: 32'hffffffff,
                      wstrb: (4'h1 << offset), size: 2'd0, write: 1'b1, instr: 1'b0};
        transfer(candidate, 1'b1);
      end
      check_registers();
    end
    transfer(word_read(MSIP_ADDR + 32'd4), 1'b1, 5);
    transfer(word_write(MTIMECMP_ADDR + 32'd8, 32'b0), 1'b1);
    transfer(word_read(MTIME_ADDR + 32'd8), 1'b1);
    transfer(word_write(UART_STATUS_ADDR + 32'd4, 32'b0), 1'b1);
    transfer(word_read(RAM_BASE), 1'b1);
    transfer(word_read(RAM_BASE + RAM_BYTES - 32'd4), 1'b1);
    transfer(word_read(RESET_PC), 1'b1);
    transfer(word_read(MTVEC_RESET), 1'b1);
    transfer(word_write(32'hfffffffc, 32'b0), 1'b1);
    check_registers();

    begin_request(word_read(MTIME_ADDR), 1'b0);
    repeat (4) step();
    reset_device();
    check_registers();
    begin_request(word_write(MSIP_ADDR, 32'd1), 1'b0);
    repeat (3) step();
    reset_device();
    check_registers();
    begin_request(word_write(MTIME_ADDR + 32'd4, 32'hdeadbeef), 1'b0);
    repeat (3) step();
    reset_device();
    check_registers();
    begin_request(word_write(UART_STATUS_ADDR, 32'hffffffff), 1'b1);
    repeat (3) step();
    reset_device();
    check_registers();
    begin_request(word_write(UART_TX_ADDR, 32'h123456a5), 1'b0);
    repeat (UART_DIV + 32'd3) step();
    reset_device();
    repeat (32'd10 * UART_DIV + 32'd2) step();
    check_registers();

    candidate = '{addr: UART_TX_ADDR, wdata: 32'hcafeb6a5, wstrb: 4'h1,
                  size: 2'd0, write: 1'b1, instr: 1'b0};
    begin_request(candidate, 1'b0);
    repeat (UART_DIV + 32'd5) step();
    if (!uart_tx) $fatal(1, "A character must not transmit before the TX response is consumed");
    finish_response();
    if (uart_tx) $fatal(1, "The start bit must begin on the successful TX response edge");
    req = word_write(UART_TX_ADDR, 32'hdead5a3c);
    #1;
    if (req_ready) $fatal(1, "Legal TX requests must be backpressured while the UART is busy");
    read_word(UART_STATUS_ADDR, 32'b0, 2);
    candidate = word_write(UART_TX_ADDR, 32'hffffffff);
    candidate.wstrb = 4'h3;
    transfer(candidate, 1'b1, 3);
    transfer(word_read(UART_TX_ADDR), 1'b1);
    req = word_write(UART_TX_ADDR, 32'hdead5a3c);
    req_valid = 1'b1;
    rsp_ready = 1'b0;
    while (model_uart_busy) begin
      step();
      if (rsp_valid) $fatal(1, "A busy UART must not accept the next character early");
    end
    if (!req_ready) $fatal(1, "The UART must release backpressure after the complete stop bit");
    step();
    if (!rsp_valid || rsp.error) $fatal(1, "The UART must accept the waiting SW once idle");
    req_valid = 1'b0;
    req = '1;
    repeat (UART_DIV + 32'd2) step();
    finish_response();
    begin_request(word_read(UART_STATUS_ADDR), 1'b0);
    if (rsp.rdata != 32'b0) $fatal(1, "STATUS must be zero while busy");
    while (model_uart_busy) step();
    repeat (3) step();
    if (rsp.rdata != 32'b0) $fatal(1, "The STATUS snapshot must not change when the UART becomes idle");
    finish_response();
    read_word(UART_STATUS_ADDR, 32'd1);

    for (int unsigned pattern = 0; pattern < 2; pattern++) begin
      candidate = word_write(UART_TX_ADDR, (pattern == 0) ? 32'h00000000 : 32'hffffffff);
      transfer(candidate, 1'b0, 3);
      while (model_uart_busy) step();
      read_word(UART_STATUS_ADDR, 32'd1);
    end
    if (frames != 4) $fatal(1, "Four complete UART frames should be checked, got %0d", frames);
    transfer(word_write(UART_TX_ADDR, 32'h00000055), 1'b0);
    repeat (32'd3 * UART_DIV) step();
    reset_device();
    repeat (32'd10 * UART_DIV + 32'd2) step();
    check_registers();
    if (model_pending || rsp_valid || model_uart_busy || !uart_tx)
      $fatal(1, "An outstanding transaction or UART character remains at the end of the test");
    $display("KV32 MMIO direct peripheral test passed: %0d cycles, %0d requests, %0d responses, %0d complete 8N1 frames, %0d clocks per bit",
             cycles, accepted, completed, frames, UART_DIV);
    $finish;
  end
endmodule
