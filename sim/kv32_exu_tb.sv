module kv32_exu_tb;
  import kv32_pkg::*;

  localparam logic [31:0] PC = RESET_PC + 32'd2;
  localparam logic [31:0] A = 32'h8000_0001;
  localparam logic [31:0] B = 32'd31;
  localparam logic [31:0] BASE = 32'h8000_0103;
  logic clk = 1'b0;
  logic rst, flush, operands_ready;
  logic in_valid, in_ready, out_valid, out_ready;
  if_ex_t in_payload;
  ex_cm_t out_payload;
  logic [4:0] rs1_addr, rs2_addr;
  logic [31:0] rs1_data, rs2_data;
  logic rd_write;
  logic [4:0] rd_addr;
  logic [31:0] rd_data;
  logic redirect_valid;
  logic [31:0] redirect_pc;
  logic nt_in_ready, nt_out_valid, nt_redirect;
  logic [31:0] nt_pc;
  logic [4:0] nt_rs1, nt_rs2;
  ex_cm_t nt_payload;
  int accepted, delivered, redirects, checked;

  kv32_exu dut (
    .clk, .rst, .flush, .operands_ready, .in_valid, .in_ready, .in_payload,
    .out_valid, .out_ready, .out_payload, .rs1_addr, .rs2_addr, .rs1_data, .rs2_data,
    .redirect_valid, .redirect_pc
  );
  kv32_exu #(.TRACE_EN(1'b0)) no_trace (
    .clk, .rst, .flush, .operands_ready, .in_valid, .in_ready(nt_in_ready), .in_payload,
    .out_valid(nt_out_valid), .out_ready, .out_payload(nt_payload),
    .rs1_addr(nt_rs1), .rs2_addr(nt_rs2), .rs1_data, .rs2_data,
    .redirect_valid(nt_redirect), .redirect_pc(nt_pc)
  );
  kv32_gpr gpr (.clk, .rst, .rs1_addr, .rs2_addr, .rs1_data, .rs2_data, .rd_write, .rd_addr, .rd_data);

  function automatic ex_cm_t without_trace(input ex_cm_t p);
    ex_cm_t clean;
    clean = p;
    clean.raw_inst = '0;
    clean.inst_valid = 1'b0;
    clean.rs1_addr = '0;
    clean.rs1_data = '0;
    clean.rs2_addr = '0;
    clean.rs2_data = '0;
    return clean;
  endfunction

  always @(posedge clk) begin
    if (rst) begin
      accepted <= 0;
      delivered <= 0;
      redirects <= 0;
    end else begin
      if (in_valid && in_ready) accepted <= accepted + 1;
      if (out_valid && out_ready) delivered <= delivered + 1;
      if (redirect_valid) redirects <= redirects + 1;
    end
    if ({nt_in_ready, nt_out_valid, nt_redirect, nt_pc, nt_rs1, nt_rs2} !==
        {in_ready, out_valid, redirect_valid, redirect_pc, rs1_addr, rs2_addr})
      $fatal(1, "TRACE_EN changed EXU control or GPR addresses");
    if (out_valid && (nt_payload !== without_trace(out_payload)))
      $fatal(1, "TRACE_EN changed non-trace payload or did not zero trace fields");
  end

  task automatic tick;
    #1; clk = 1'b1;
    #1; clk = 1'b0;
    #1;
  endtask

  task automatic write_gpr(input logic [4:0] addr, input logic [31:0] data);
    rd_write = 1'b1;
    rd_addr = addr;
    rd_data = data;
    tick();
    rd_write = 1'b0;
  endtask

  function automatic logic [31:0] enc_i(input logic [11:0] imm, input logic [4:0] s1,
      input logic [2:0] f3, input logic [4:0] d, input logic [6:0] opcode);
    return {imm, s1, f3, d, opcode};
  endfunction

  function automatic logic [31:0] enc_r(input logic [6:0] f7, input logic [2:0] f3);
    return {f7, 5'd2, 5'd1, f3, 5'd1, 7'h33}; // rd=rs1
  endfunction

  function automatic if_ex_t packet(input logic [31:0] inst);
    return '{pc: PC, inst: inst, raw_inst: inst, is_compressed: 1'b0, inst_valid: 1'b1, exception: '0};
  endfunction

  // The baseline uses only fetch metadata; each case supplies expected decode/exception.
  /* verilator lint_off UNUSEDSIGNAL */
  function automatic ex_cm_t base_result(input if_ex_t p);
  /* verilator lint_on UNUSEDSIGNAL */
    ex_cm_t e;
    e = '0;
    e.pc = p.pc;
    e.next_pc = p.pc + (p.is_compressed ? 32'd2 : 32'd4);
    e.raw_inst = p.inst_valid ? p.raw_inst : 32'b0;
    e.inst_valid = p.inst_valid;
    return e;
  endfunction

  task automatic check_out(input ex_cm_t expected, input bit redirect);
    if (!out_valid || (out_payload !== expected))
      $fatal(1, "EX/CM mismatch pc=%h inst=%h valid=%b\nexpected=%h\nactual  =%h",
             expected.pc, expected.raw_inst, out_valid, expected, out_payload);
    if ((redirect_valid !== redirect) || (redirect_pc !== (redirect ? expected.next_pc : 32'b0)))
      $fatal(1, "Redirect mismatch pc=%h inst=%h valid=%b target=%h",
             expected.pc, expected.raw_inst, redirect_valid, redirect_pc);
    if ({rs1_addr, rs2_addr} !== {expected.rs1_addr, expected.rs2_addr})
      $fatal(1, "GPR read address mismatch inst=%h", expected.raw_inst);
    checked++;
  endtask

  task automatic run_case(input if_ex_t p, input ex_cm_t expected, input bit redirect = 0);
    in_payload = p;
    in_valid = 1'b1;
    out_ready = 1'b1;
    #1;
    if (!in_ready || out_valid || redirect_valid) $fatal(1, "Empty slot was not ready or bypassed");
    tick();
    in_valid = 1'b0;
    check_out(expected, redirect);
    tick();
    if (out_valid || !in_ready || redirect_valid) $fatal(1, "Slot did not empty after delivery");
  endtask

  task automatic illegal(input logic [31:0] insn);
    if_ex_t p;
    ex_cm_t e;
    p = packet(insn);
    e = base_result(p);
    e.exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
    run_case(p, e);
  endtask

  task automatic alu_case(input logic [31:0] inst, input logic [31:0] result,
      input bit r1, input bit r2);
    if_ex_t p;
    ex_cm_t e;
    p = packet(inst);
    e = base_result(p);
    e.rd_write = 1'b1;
    e.rd_addr = inst[11:7];
    e.rd_data = result;
    if (r1) begin e.rs1_addr = 5'd1; e.rs1_data = A; end
    if (r2) begin e.rs2_addr = 5'd2; e.rs2_data = B; end
    run_case(p, e);
  endtask

  task automatic test_alu;
    logic [31:0] reg_results [0:7];
    reg_results = '{32'h8000_0020, 32'h8000_0000, 32'd1, 32'd0,
                    32'h8000_001e, 32'd1, 32'h8000_001f, 32'd1};
    for (int unsigned f3 = 0; f3 < 8; f3++) alu_case(enc_r(7'h00, f3[2:0]), reg_results[f3], 1, 1);
    alu_case(enc_r(7'h20, 3'd0), 32'h7fff_ffe2, 1, 1);
    alu_case(enc_r(7'h20, 3'd5), 32'hffff_ffff, 1, 1);
    alu_case(32'h89ab_c2b7, 32'h89ab_c000, 0, 0); // LUI
    alu_case(32'hffff_f297, PC - 32'h1000, 0, 0); // AUIPC
    alu_case(enc_i(12'hfff, 5'd1, 3'd0, 5'd5, 7'h13), 32'h8000_0000, 1, 0);
    alu_case(enc_i(12'h000, 5'd1, 3'd2, 5'd5, 7'h13), 32'd1, 1, 0);
    alu_case(enc_i(12'hfff, 5'd1, 3'd3, 5'd5, 7'h13), 32'd1, 1, 0);
    alu_case(enc_i(12'hfff, 5'd1, 3'd4, 5'd5, 7'h13), 32'h7fff_fffe, 1, 0);
    alu_case(enc_i(12'h008, 5'd1, 3'd6, 5'd5, 7'h13), 32'h8000_0009, 1, 0);
    alu_case(enc_i(12'hfff, 5'd1, 3'd7, 5'd5, 7'h13), A, 1, 0);
    alu_case(enc_i(12'h000, 5'd1, 3'd1, 5'd5, 7'h13), A, 1, 0);
    alu_case(enc_i(12'h01f, 5'd1, 3'd5, 5'd5, 7'h13), 32'd1, 1, 0);
    alu_case(enc_i(12'h41f, 5'd1, 3'd5, 5'd5, 7'h13), 32'hffff_ffff, 1, 0);
    alu_case(enc_i(12'hfff, 5'd0, 3'd0, 5'd0, 7'h13), 32'hffff_ffff, 0, 0); // legal HINT
  endtask

  task automatic test_branch;
    if_ex_t p;
    ex_cm_t e;
    bit taken;
    logic [4:0] r1, r2;
    for (int unsigned f3 = 0; f3 < 8; f3++) begin
      if ((f3 == 2) || (f3 == 3)) continue;
      // Check (A,B), (B,A), (A,A); A < B signed but A > B unsigned.
      for (int unsigned pair = 0; pair < 3; pair++) begin
        r1 = (pair == 1) ? 5'd2 : 5'd1;
        r2 = (pair == 0) ? 5'd2 : 5'd1;
        case (f3)
          0: taken = (pair == 2);
          1: taken = (pair != 2);
          4: taken = (pair == 0);
          5: taken = (pair != 0);
          6: taken = (pair == 1);
          7: taken = (pair != 1);
          default: $fatal(1, "Unexpected branch selector in test");
        endcase
        // The -2 offset exercises all B immediate slices and a halfword target.
        p = packet({7'b1111111, r2, r1, f3[2:0], 5'b11111, 7'h63});
        e = base_result(p);
        if (taken) e.next_pc = PC - 32'd2;
        e.rs1_addr = r1;
        e.rs1_data = (pair == 1) ? B : A;
        e.rs2_addr = r2;
        e.rs2_data = (pair == 0) ? B : A;
        run_case(p, e, taken);
      end
    end

    p = packet(32'hffe0_00ef); // JAL x1, -0xff802
    e = base_result(p);
    e.next_pc = PC - 32'h000f_f802;
    e.rd_write = 1'b1;
    e.rd_addr = 5'd1;
    e.rd_data = PC + 32'd4;
    run_case(p, e, 1);

    p = packet(32'h0020_00ef); // expanded C.JAL +2, even if target equals seq_pc
    p.is_compressed = 1'b1;
    p.raw_inst = 32'h2009;
    e = base_result(p);
    e.next_pc = PC + 32'd2;
    e.rd_write = 1'b1;
    e.rd_addr = 5'd1;
    e.rd_data = PC + 32'd2;
    run_case(p, e, 1);

    for (int unsigned offset = 0; offset < 4; offset++) begin
      p = packet(enc_i(12'(offset), 5'd3, 3'd0, 5'd1, 7'h67));
      if (offset == 0) begin
        p.is_compressed = 1'b1;
        p.raw_inst = 32'h9182; // C.JALR x3
      end
      e = base_result(p);
      e.rs1_addr = 5'd3;
      e.rs1_data = BASE;
      e.rd_write = 1'b1;
      e.rd_addr = 5'd1;
      e.rd_data = e.next_pc;
      e.next_pc = (BASE + offset) & 32'hffff_fffe;
      run_case(p, e, 1);
    end
  endtask

  task automatic test_lsu;
    if_ex_t p;
    ex_cm_t e;
    pma_kind_t kind;
    amo_op_t amo;
    bit legal;
    for (int unsigned f3 = 0; f3 < 8; f3++) begin
      p = packet(enc_i(12'hfff, 5'd3, f3[2:0], 5'd0, 7'h03));
      e = base_result(p);
      e.op = CM_OP_LSU;
      e.lsu.kind = PMA_LOAD;
      e.lsu.addr = BASE - 32'd1;
      e.lsu.size = f3[1:0];
      e.lsu.is_unsigned = f3[2];
      e.rs1_addr = 5'd3;
      e.rs1_data = BASE;
      e.rd_write = 1'b1; // Load to x0 must still reach LSU, even if misaligned.
      if (f3 inside {0, 1, 2, 4, 5}) run_case(p, e);
      else illegal(p.inst);

      p = packet({7'h7f, 5'd1, 5'd3, f3[2:0], 5'h1f, 7'h23}); // -1(x3)
      e = base_result(p);
      e.op = CM_OP_LSU;
      e.lsu.kind = PMA_STORE;
      e.lsu.addr = BASE - 32'd1;
      e.lsu.size = f3[1:0];
      e.lsu.store_data = A;
      e.rs1_addr = 5'd3;
      e.rs1_data = BASE;
      e.rs2_addr = 5'd1;
      e.rs2_data = A;
      if (f3 <= 2) run_case(p, e);
      else illegal(p.inst);
    end

    for (int unsigned f5 = 0; f5 < 32; f5++) begin
      legal = 1;
      kind = PMA_AMO;
      amo = AMO_SWAP;
      case (f5)
        0: amo = AMO_ADD;
        1: amo = AMO_SWAP;
        2: kind = PMA_LR;
        3: kind = PMA_SC;
        4: amo = AMO_XOR;
        8: amo = AMO_OR;
        12: amo = AMO_AND;
        16: amo = AMO_MIN;
        20: amo = AMO_MAX;
        24: amo = AMO_MINU;
        28: amo = AMO_MAXU;
        default: legal = 0;
      endcase
      for (int unsigned order_bits = 0; order_bits < 4; order_bits++) begin
        p = packet({f5[4:0], order_bits[1:0], (kind == PMA_LR ? 5'd0 : 5'd2),
                    5'd3, 3'd2, 5'd0, 7'h2f});
        e = base_result(p);
        e.op = CM_OP_LSU;
        e.lsu.kind = kind;
        e.lsu.addr = BASE;
        e.lsu.size = 2'd2;
        e.lsu.amo_op = amo;
        e.lsu.aq = order_bits[1];
        e.lsu.rl = order_bits[0];
        e.rs1_addr = 5'd3;
        e.rs1_data = BASE;
        if (kind != PMA_LR) begin
          e.lsu.store_data = B;
          e.rs2_addr = 5'd2;
          e.rs2_data = B;
        end
        e.rd_write = 1'b1;
        if (legal) run_case(p, e);
        else illegal(p.inst);
      end
    end
    illegal(32'h1011_a02f); // LR with rs2 != x0
    illegal(32'h1001_902f); // non-word atomic
    illegal(32'h0001_b02f); // RV64 AMOADD.D
  endtask

  task automatic test_system;
    if_ex_t p;
    ex_cm_t e;
    logic [4:0] r, d;
    for (int unsigned f3 = 1; f3 < 8; f3++) begin
      if (f3 == 4) continue;
      for (int unsigned src = 0; src < 3; src++) begin
        r = (src == 0) ? 5'd0 : ((src == 1) ? 5'd4 : 5'd1);
        d = (src == 2) ? 5'd1 : 5'd0;
        p = packet(enc_i(12'hfff, r, f3[2:0], d, 7'h73)); // permission left to Commit
        e = base_result(p);
        e.op = CM_OP_CSR;
        e.rd_addr = d;
        e.rd_write = 1'b1;
        e.csr.addr = 12'hfff;
        case (f3[1:0])
          1: e.csr.op = CSR_WRITE;
          2: e.csr.op = CSR_SET;
          default: e.csr.op = CSR_CLEAR;
        endcase
        e.csr.read_en = (e.csr.op != CSR_WRITE) || (d != 0);
        e.csr.write_en = (e.csr.op == CSR_WRITE) || (r != 0);
        if (f3[2]) e.csr.src = {27'b0, r};
        else begin
          e.csr.src = (r == 1) ? A : 32'b0;
          e.rs1_addr = r;
          e.rs1_data = e.csr.src;
        end
        run_case(p, e);
      end
    end

    p = packet(32'h3020_0073);
    e = base_result(p);
    e.op = CM_OP_MRET;
    run_case(p, e);
    p = packet(32'h1050_0073);
    run_case(p, base_result(p));
    for (int unsigned fm = 0; fm < 16; fm++) begin
      p = packet({fm[3:0], 8'h31, 5'd1, 3'd0, 5'd2, 7'h0f});
      e = base_result(p);
      e.op = CM_OP_FENCE;
      run_case(p, e);
    end
    p = packet(32'h8330_000f); // FENCE.TSO
    e = base_result(p);
    e.op = CM_OP_FENCE;
    run_case(p, e);
    p = packet(32'h0100_000f); // PAUSE
    e = base_result(p);
    e.op = CM_OP_FENCE;
    run_case(p, e);
  endtask

  task automatic test_faults;
    if_ex_t p;
    ex_cm_t e;
    // Sweep every funct7 for reserved OP and immediate shift selectors.
    for (int unsigned f7 = 0; f7 < 128; f7++) begin
      for (int unsigned f3 = 0; f3 < 8; f3++) begin
        if ((f7 != 0) && !((f7 == 32) && ((f3 == 0) || (f3 == 5))))
          illegal(enc_r(f7[6:0], f3[2:0]));
      end
      if (f7 != 0) illegal(enc_i({f7[6:0], 5'd1}, 5'd1, 3'd1, 5'd0, 7'h13));
      if ((f7 != 0) && (f7 != 32)) illegal(enc_i({f7[6:0], 5'd1}, 5'd1, 3'd5, 5'd0, 7'h13));
    end
    illegal(32'hfff1_1067); // JALR funct3 != 0, even when rd=x0
    illegal(32'h0020_a063); // reserved branch funct3
    illegal(32'h0020_b063);
    illegal(32'h0000_100f); // FENCE.I
    illegal(32'h3020_00f3); // malformed MRET (rd=x1)
    illegal(32'h1050_8073); // malformed WFI (rs1=x1)
    illegal(32'h0010_8073); // malformed EBREAK (rs1=x1)
    illegal(32'h0000_00f3); // malformed ECALL (rd=x1)
    illegal(32'h1020_0073); // unsupported SRET
    illegal(32'hfff0_4073); // reserved CSR funct3
    illegal(32'h0000_0000);

    p = packet(32'h0000_0073);
    e = base_result(p);
    e.exception = '{valid: 1'b1, cause: 4'd11, tval: 32'b0};
    run_case(p, e);
    p = packet(32'h0010_0073);
    e = base_result(p);
    e.exception = '{valid: 1'b1, cause: 4'd3, tval: 32'b0};
    run_case(p, e);
    p.raw_inst = 32'h9002;
    p.is_compressed = 1'b1;
    e = base_result(p);
    e.exception = '{valid: 1'b1, cause: 4'd3, tval: 32'b0};
    run_case(p, e);

    // IFU exceptions override even a word that would redirect, use a GPR, or trap.
    p = packet(32'h0001_80e7); // JALR x1,x3,0
    p.inst_valid = 1'b0;
    p.raw_inst = '0;
    p.exception = '{valid: 1'b1, cause: 4'd1, tval: PC + 32'd2};
    e = base_result(p);
    e.exception = p.exception;
    run_case(p, e);
    p = packet(32'h0010_0073);
    p.is_compressed = 1'b1;
    p.raw_inst = 32'h0000; // reserved compressed encoding
    p.exception = '{valid: 1'b1, cause: 4'd2, tval: 32'b0};
    e = base_result(p);
    e.exception = p.exception;
    run_case(p, e);
    p.is_compressed = 1'b0;
    p.raw_inst = 32'h001f; // unsupported length prefix retains only its first parcel
    e = base_result(p);
    e.exception = p.exception;
    run_case(p, e);
  endtask

  task automatic test_pipeline;
    if_ex_t load, add, jump, wrong_path;
    ex_cm_t e, held;
    int a0, d0, r0;
    load = packet(enc_i(12'd1, 5'd3, 3'd2, 5'd5, 7'h03));
    add = packet({7'd0, 5'd2, 5'd5, 3'd0, 5'd6, 7'h33});
    add.pc = PC + 32'd4;
    jump = packet(32'h0020_00ef);
    wrong_path = packet(enc_i(12'd7, 5'd1, 3'd0, 5'd1, 7'h13));
    a0 = accepted;
    d0 = delivered;
    r0 = redirects;
    out_ready = 1'b0;
    in_valid = 1'b1;
    in_payload = load;
    tick();
    held = base_result(load);
    held.op = CM_OP_LSU;
    held.rd_write = 1'b1;
    held.rd_addr = 5'd5;
    held.lsu.kind = PMA_LOAD;
    held.lsu.addr = BASE + 32'd1;
    held.lsu.size = 2'd2;
    held.rs1_addr = 5'd3;
    held.rs1_data = BASE;
    in_payload = add;
    repeat (4) begin
      #1;
      if (in_ready) $fatal(1, "Full stalled slot allowed overwrite");
      check_out(held, 0);
      tick();
    end
    out_ready = 1'b1;
    #1;
    if (!in_ready) $fatal(1, "Full slot did not allow simultaneous replacement");
    check_out(held, 0);
    tick();
    operands_ready = 1'b0;
    in_payload = wrong_path;
    #1;
    if (out_valid || in_ready || (rs1_addr != 5'd5) || (rs1_data != 0))
      $fatal(1, "Dependent ADD did not wait with the old GPR value");
    tick();
    rd_addr = 5'd5;
    rd_data = 32'd17;
    rd_write = 1'b1;
    #1;
    if (out_valid || in_ready || (rs1_data != 0)) $fatal(1, "Premature valid or GPR write bypass");
    tick();
    rd_write = 1'b0;
    in_valid = 1'b0;
    operands_ready = 1'b1;
    out_ready = 1'b0;
    #1;
    e = base_result(add);
    e.rd_write = 1'b1;
    e.rd_addr = 5'd6;
    e.rd_data = 32'd48;
    e.rs1_addr = 5'd5;
    e.rs1_data = 32'd17;
    e.rs2_addr = 5'd2;
    e.rs2_data = B;
    check_out(e, 0);
    tick();
    out_ready = 1'b1;
    tick();
    if (out_valid || accepted != a0 + 2 || delivered != d0 + 2)
      $fatal(1, "Hold/replacement did not preserve exactly two instructions");

    out_ready = 1'b0;
    in_valid = 1'b1;
    in_payload = jump;
    tick();
    in_payload = wrong_path;
    e = base_result(jump);
    e.rd_write = 1'b1;
    e.rd_addr = 5'd1;
    e.rd_data = PC + 32'd4;
    e.next_pc = PC + 32'd2;
    repeat (3) begin
      check_out(e, 0);
      tick();
    end
    out_ready = 1'b1;
    #1;
    check_out(e, 1);
    if (in_ready) $fatal(1, "Redirect allowed a wrong-path replacement");
    tick();
    in_valid = 1'b0;
    if (out_valid || !in_ready || redirect_valid || redirects != r0 + 1 ||
        accepted != a0 + 3 || delivered != d0 + 3)
      $fatal(1, "Redirect did not deliver exactly once, or allowed a replacement");

    // Interrupt selection can stall a valid jump before the next-cycle flush.
    out_ready = 1'b0;
    in_valid = 1'b1;
    in_payload = jump;
    tick();
    check_out(e, 0);
    in_payload = wrong_path;
    flush = 1'b1;
    operands_ready = 1'b0;
    out_ready = 1'b1;
    #1;
    if (in_ready || out_valid || redirect_valid) $fatal(1, "Flush did not mask both handshakes");
    tick();
    in_valid = 1'b0;
    flush = 1'b0;
    operands_ready = 1'b1;
    #1;
    if (out_valid || !in_ready || redirect_valid || accepted != a0 + 4 || delivered != d0 + 3)
      $fatal(1, "Flushed jump leaked after flush");

    // An older exception kills a younger instruction before operands become valid.
    operands_ready = 1'b0;
    in_valid = 1'b1;
    in_payload = add;
    tick();
    if (out_valid || in_ready) $fatal(1, "Busy Commit did not hold its younger instruction");
    flush = 1'b1;
    tick();
    flush = 1'b0;
    in_valid = 1'b0;
    operands_ready = 1'b1;
    #1;
    if (out_valid || !in_ready) $fatal(1, "Younger dependent instruction survived older fault");

    // Also check same-cycle flush with a ready taken jump: flush alone blocks it.
    in_payload = jump;
    in_valid = 1'b1;
    out_ready = 1'b0;
    tick();
    check_out(e, 0);
    out_ready = 1'b1;
    flush = 1'b1;
    #1;
    if (in_ready || out_valid || redirect_valid) $fatal(1, "Flush lost priority over a ready jump");
    tick();
    in_valid = 1'b0;
    flush = 1'b0;
    #1;
    if (out_valid || !in_ready || redirect_valid) $fatal(1, "Flushed slot was not cleared");
  endtask

  initial begin
    rst = 1'b1;
    flush = 1'b0;
    operands_ready = 1'b1;
    in_valid = 1'b0;
    in_payload = '0;
    out_ready = 1'b1;
    rd_write = 1'b0;
    rd_addr = '0;
    rd_data = '0;
    checked = 0;
    tick();
    tick();
    rst = 1'b0;
    write_gpr(5'd0, 32'hffff_ffff);
    write_gpr(5'd1, A);
    write_gpr(5'd2, B);
    write_gpr(5'd3, BASE);
    test_alu();
    test_branch();
    test_lsu();
    test_system();
    test_faults();
    test_pipeline();

    // Reset a nonempty slot while input and Commit are ready, and verify the GPR reset.
    in_valid = 1'b1;
    in_payload = packet(32'h0020_00ef);
    out_ready = 1'b0;
    tick();
    rst = 1'b1;
    out_ready = 1'b1;
    rd_write = 1'b1;
    rd_addr = 5'd1;
    rd_data = A;
    #1;
    if (in_ready || out_valid || redirect_valid) $fatal(1, "Reset did not mask a ready jump");
    tick();
    tick();
    rst = 1'b0;
    rd_write = 1'b0;
    in_valid = 1'b0;
    begin
      if_ex_t p;
      ex_cm_t e;
      p = packet(enc_r(7'd0, 3'd0));
      e = base_result(p);
      e.rs1_addr = 5'd1;
      e.rs2_addr = 5'd2;
      e.rd_write = 1'b1;
      e.rd_addr = 5'd1;
      run_case(p, e);
    end
    $display("PASS Gate C: %0d EX/CM payload checks, handshake/RAW/flush/reset/redirect, TRACE_EN=0/1", checked);
    $finish;
  end
endmodule
