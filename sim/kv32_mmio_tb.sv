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
        default: $fatal(1, "参考模型遇到未定义的成功读取");
      endcase
    end
    return result;
  endfunction

  task automatic check_bus;
    logic expected_ready;
    expected_ready = !rst && !model_pending
                  && !(model_uart_busy && access_ok(req) && (req.addr == UART_TX_ADDR));
    if (req_ready !== expected_ready)
      $fatal(1, "周期 %0d: req_ready 错误，地址 %08x", cycles, req.addr);
    if (rsp_valid !== (!rst && model_pending))
      $fatal(1, "周期 %0d: 响应丢失、过早或重复", cycles);
    if (!rst && model_pending && (rsp !== model_rsp))
      $fatal(1, "周期 %0d: 响应快照/背压稳定性错误，实际 %09x，预期 %09x",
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
      $fatal(1, "请求与响应不得在同一沿接受");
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
          if (!access_ok(model_req)) $fatal(1, "非法事务不得提交");
          case (model_req.addr)
            MSIP_ADDR: model_msip = model_req.wdata[0];
            MTIMECMP_ADDR: model_compare[31:0] = model_req.wdata;
            MTIMECMP_ADDR + 32'd4: model_compare[63:32] = model_req.wdata;
            MTIME_ADDR: model_time = {preedge_time[63:32], model_req.wdata};
            MTIME_ADDR + 32'd4: model_time = {model_req.wdata, preedge_time[31:0]};
            UART_TX_ADDR: begin
              if (model_uart_busy) $fatal(1, "无 FIFO 的 UART 不得覆盖忙字符");
              model_uart_busy = 1'b1;
              model_uart_data = model_req.wdata[7:0];
              model_uart_age = 0;
            end
            default: $fatal(1, "参考模型遇到未定义的成功写入");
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
    if (cycles > 100000) $fatal(1, "直接外设测试超时");
    check_bus();
    if (irq_msip !== model_msip) $fatal(1, "周期 %0d: msip 副作用/掩码错误", cycles);
    if (irq_mtip !== (model_time >= model_compare))
      $fatal(1, "周期 %0d: mtime/mtimecmp 写优先级或无符号比较错误", cycles);
    expected_tx = 1'b1;
    if (model_uart_busy) begin
      if (model_uart_age < UART_DIV) expected_tx = 1'b0;
      else if (model_uart_age < (32'd9 * UART_DIV))
        expected_tx = model_uart_data[3'((model_uart_age / UART_DIV) - 32'd1)];
    end
    if (uart_tx !== expected_tx)
      $fatal(1, "周期 %0d: UART 第 %0d 拍电平错误，实际 %b，预期 %b",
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
    if (rsp !== '0) $fatal(1, "复位必须清除旧响应载荷");
  endtask

  task automatic begin_request(input mem_req_t value, input logic expected_error);
    req = value;
    req_valid = 1'b1;
    rsp_ready = 1'b0;
    step();
    if (!rsp_valid) $fatal(1, "请求应立即接受并在该沿后呈现响应");
    if (rsp.error !== expected_error)
      $fatal(1, "地址 %08x 的访问合法性错误", value.addr);
    req_valid = 1'b0;
    req = '1;
  endtask

  task automatic finish_response;
    rsp_ready = 1'b1;
    step();
    if (rsp_valid) $fatal(1, "已消费的响应不得保留");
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
      $fatal(1, "地址 %08x: 实际 %08x，预期 PREEDGE 值 %08x", addr, rsp.rdata, expected);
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
    if (UART_DIV == 32'd0) $fatal(1, "UART_DIV 必须大于零");
    reset_device();
    check_registers();

    req = word_write(MSIP_ADDR, 32'hffffffff);
    req_valid = 1'b1;
    rsp_ready = 1'b1;
    step();
    if (irq_msip || !rsp_valid) $fatal(1, "接受请求的边沿不得提交写入");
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
    if (!irq_mtip) $fatal(1, "mtime 低半只能在响应消费时触发 MTIP");
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'd1), 1'b0, 5);
    if (irq_mtip) $fatal(1, "mtimecmp 高半只能在响应消费时清除 MTIP");
    transfer(word_write(MTIME_ADDR + 32'd4, 32'd2), 1'b0, 5);
    if (!irq_mtip) $fatal(1, "mtime 高半只能在响应消费时触发 MTIP");
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'd2), 1'b0);
    transfer(word_write(MTIMECMP_ADDR, 32'b0), 1'b0, 7);
    if (!irq_mtip) $fatal(1, "mtimecmp 低半只能在响应消费时触发 MTIP");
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
    if (!irq_mtip) $fatal(1, "mtime 等于 mtimecmp 时必须立即置位 MTIP");
    read_word(MTIME_ADDR, 32'hffffffff);
    read_word(MTIME_ADDR + 32'd4, 32'b0);
    if (irq_mtip) $fatal(1, "64 位 mtime 溢出后必须重新比较");

    transfer(word_write(MTIME_ADDR + 32'd4, 32'h80000000), 1'b0);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'h7fffffff), 1'b0, 5);
    if (!irq_mtip) $fatal(1, "MTIP 必须执行无符号比较");
    read_word(MTIMECMP_ADDR, 32'hffffffff);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'hffffffff), 1'b0);
    if (irq_mtip) $fatal(1, "mtimecmp 高半写入必须立即生效");
    transfer(word_write(MTIMECMP_ADDR, 32'b0), 1'b0, 4);
    read_word(MTIMECMP_ADDR + 32'd4, 32'hffffffff);
    transfer(word_write(MTIMECMP_ADDR + 32'd4, 32'b0), 1'b0);
    if (!irq_mtip) $fatal(1, "mtimecmp 两半不得等待隐藏的原子提交");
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
    if (!uart_tx) $fatal(1, "未消费 TX 响应时不得发射字符");
    finish_response();
    if (uart_tx) $fatal(1, "成功 TX 响应沿必须开始起始位");
    req = word_write(UART_TX_ADDR, 32'hdead5a3c);
    #1;
    if (req_ready) $fatal(1, "UART 忙时合法 TX 请求必须背压");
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
      if (rsp_valid) $fatal(1, "忙 UART 不得提前接受下一个字符");
    end
    if (!req_ready) $fatal(1, "停止位完整结束后 UART 必须解除背压");
    step();
    if (!rsp_valid || rsp.error) $fatal(1, "UART 空闲后必须接受等待的 SW");
    req_valid = 1'b0;
    req = '1;
    repeat (UART_DIV + 32'd2) step();
    finish_response();
    begin_request(word_read(UART_STATUS_ADDR), 1'b0);
    if (rsp.rdata != 32'b0) $fatal(1, "忙时 STATUS 必须为零");
    while (model_uart_busy) step();
    repeat (3) step();
    if (rsp.rdata != 32'b0) $fatal(1, "STATUS 快照不得随 UART 空闲而改变");
    finish_response();
    read_word(UART_STATUS_ADDR, 32'd1);

    for (int unsigned pattern = 0; pattern < 2; pattern++) begin
      candidate = word_write(UART_TX_ADDR, (pattern == 0) ? 32'h00000000 : 32'hffffffff);
      transfer(candidate, 1'b0, 3);
      while (model_uart_busy) step();
      read_word(UART_STATUS_ADDR, 32'd1);
    end
    if (frames != 4) $fatal(1, "应完整检查四个 UART 帧，实际 %0d", frames);
    transfer(word_write(UART_TX_ADDR, 32'h00000055), 1'b0);
    repeat (32'd3 * UART_DIV) step();
    reset_device();
    repeat (32'd10 * UART_DIV + 32'd2) step();
    check_registers();
    if (model_pending || rsp_valid || model_uart_busy || !uart_tx)
      $fatal(1, "测试结束时存在残留事务或 UART 字符");
    $display("KV32 MMIO 直接外设测试成功：%0d 周期，%0d 请求，%0d 响应，%0d 个完整 8N1 帧，每位 %0d 时钟",
             cycles, accepted, completed, frames, UART_DIV);
    $finish;
  end
endmodule
