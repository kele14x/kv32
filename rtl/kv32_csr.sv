module kv32_csr (
  input  logic clk,
  input  logic rst,
  input  logic irq_msip,
  input  logic irq_mtip,
  input  logic irq_meip,
  input  logic csr_valid,
  input  logic [11:0] csr_addr,
  input  logic csr_write,
  input  logic [31:0] csr_wdata,
  input  logic retire,
  input  logic trap_enter,
  input  logic mret,
  input  logic [31:0] trap_pc,
  input  logic [31:0] trap_cause,
  input  logic [31:0] trap_tval,
  output logic csr_legal,
  output logic [31:0] csr_rdata,
  output logic [31:0] csr_wvalue,
  output logic [31:0] mtvec,
  output logic [31:0] mepc,
  output logic irq_eligible,
  output logic [31:0] irq_cause,
  output logic [31:0] post_mstatus,
  output logic [31:0] post_mepc,
  output logic [31:0] post_mcause,
  output logic [31:0] post_mtval
);
  import kv32_pkg::MTVEC_RESET;

  logic [31:0] mstatus_q, mstatus_d;
  logic [31:0] mie_q, mie_d;
  logic [31:0] mtvec_q, mtvec_d;
  logic [31:0] mcountinhibit_q, mcountinhibit_d;
  logic [31:0] mscratch_q, mscratch_d;
  logic [31:0] mepc_q, mepc_d;
  logic [31:0] mcause_q, mcause_d;
  logic [31:0] mtval_q, mtval_d;
  logic [63:0] mcycle_q, mcycle_d;
  logic [63:0] minstret_q, minstret_d;
  logic [31:0] mip_live, irq_pending;
  logic csr_exists, csr_commit;

  assign csr_legal = csr_valid && csr_exists
                  && !(csr_write && (csr_addr[11:10] == 2'b11));
  assign csr_commit = retire && csr_valid && csr_write && csr_legal;
  assign mtvec = mtvec_q;
  assign mepc = mepc_q;
  assign post_mstatus = mstatus_d;
  assign post_mepc = mepc_d;
  assign post_mcause = mcause_d;
  assign post_mtval = mtval_d;

  // Pending bits directly reflect synchronous levels; neither CSR writes nor trap entry clear interrupt sources.
  assign mip_live = {20'b0, irq_meip, 3'b0, irq_mtip, 3'b0, irq_msip, 3'b0};
  assign irq_pending = mie_q & mip_live & 32'h00000888;
  // Committed register state is used directly at the next instruction boundary, without extra delay or bypass.
  assign irq_eligible = mstatus_q[3] && (irq_pending != 32'b0);

  always_comb begin
    irq_cause = 32'b0;
    if (irq_eligible) begin
      if (irq_pending[11]) irq_cause = 32'h8000000b;
      else if (irq_pending[3]) irq_cause = 32'h80000003;
      else if (irq_pending[7]) irq_cause = 32'h80000007;
    end
  end

  always_comb begin
    csr_exists = 1'b1;
    csr_rdata = 32'b0;
    case (csr_addr)
      12'h300: csr_rdata = mstatus_q;
      12'h301: csr_rdata = 32'h40000105;
      12'h304: csr_rdata = mie_q;
      12'h305: csr_rdata = mtvec_q;
      12'h310: csr_rdata = 32'b0;
      12'h320: csr_rdata = mcountinhibit_q;
      12'h340: csr_rdata = mscratch_q;
      12'h341: csr_rdata = mepc_q;
      12'h342: csr_rdata = mcause_q;
      12'h343: csr_rdata = mtval_q;
      12'h344: csr_rdata = mip_live;
      12'hb00: csr_rdata = mcycle_q[31:0];
      12'hb80: csr_rdata = mcycle_q[63:32];
      12'hb02: csr_rdata = minstret_q[31:0];
      12'hb82: csr_rdata = minstret_q[63:32];
      12'hf11, 12'hf12, 12'hf13, 12'hf14, 12'hf15: csr_rdata = 32'b0;
      default: begin
        csr_exists = ((csr_addr >= 12'hb03) && (csr_addr <= 12'hb1f))
                  || ((csr_addr >= 12'hb83) && (csr_addr <= 12'hb9f))
                  || ((csr_addr >= 12'h323) && (csr_addr <= 12'h33f));
      end
    endcase
  end

  always_comb begin
    csr_wvalue = 32'b0;
    case (csr_addr)
      12'h300: csr_wvalue = 32'h00001800 | (csr_wdata & 32'h00000088);
      12'h301: csr_wvalue = 32'h40000105;
      12'h304: csr_wvalue = csr_wdata & 32'h00000888;
      12'h305: csr_wvalue = csr_wdata & 32'hfffffffc;
      12'h341: csr_wvalue = csr_wdata & 32'hfffffffe;
      12'h320: csr_wvalue = csr_wdata & 32'h00000005;
      12'h340, 12'h343, 12'hb00, 12'hb80, 12'hb02, 12'hb82:
        csr_wvalue = csr_wdata;
      12'h342: begin
        case (csr_wdata)
          32'd0, 32'd1, 32'd2, 32'd3, 32'd4, 32'd5, 32'd6, 32'd7, 32'd11,
          32'h80000003, 32'h80000007, 32'h8000000b: csr_wvalue = csr_wdata;
          default: csr_wvalue = csr_wdata[31] ? 32'h80000003 : 32'b0;
        endcase
      end
      12'h344: csr_wvalue = mip_live;
      default: begin end
    endcase
  end

  always_comb begin
    mstatus_d = mstatus_q;
    mie_d = mie_q;
    mtvec_d = mtvec_q;
    mcountinhibit_d = mcountinhibit_q;
    mscratch_d = mscratch_q;
    mepc_d = mepc_q;
    mcause_d = mcause_q;
    mtval_d = mtval_q;
    mcycle_d = mcycle_q;
    minstret_d = minstret_q;

    if (!mcountinhibit_q[0]) mcycle_d = mcycle_q + 64'd1;
    if (retire && !mcountinhibit_q[2]) minstret_d = minstret_q + 64'd1;

    if (trap_enter) begin
      mstatus_d = 32'h00001800 | ((mstatus_q & 32'h00000008) << 4);
      mepc_d = trap_pc & 32'hfffffffe;
      mcause_d = trap_cause;
      mtval_d = trap_tval;
    end else if (mret) begin
      mstatus_d = 32'h00001880 | ((mstatus_q & 32'h00000080) >> 4);
    end else if (csr_commit) begin
      case (csr_addr)
        12'h300: mstatus_d = csr_wvalue;
        12'h304: mie_d = csr_wvalue;
        12'h305: mtvec_d = csr_wvalue;
        12'h320: mcountinhibit_d = csr_wvalue;
        12'h340: mscratch_d = csr_wvalue;
        12'h341: mepc_d = csr_wvalue;
        12'h342: mcause_d = csr_wvalue;
        12'h343: mtval_d = csr_wvalue;
        12'hb00: mcycle_d = {mcycle_q[63:32], csr_wvalue};
        12'hb80: mcycle_d = {csr_wvalue, mcycle_q[31:0]};
        12'hb02: minstret_d = {minstret_q[63:32], csr_wvalue};
        12'hb82: minstret_d = {csr_wvalue, minstret_q[31:0]};
        default: begin end
      endcase
    end

    if (rst) begin
      mstatus_d = 32'h00001800;
      mie_d = 32'b0;
      mtvec_d = MTVEC_RESET;
      mcountinhibit_d = 32'b0;
      mscratch_d = 32'b0;
      mepc_d = 32'b0;
      mcause_d = 32'b0;
      mtval_d = 32'b0;
      mcycle_d = 64'b0;
      minstret_d = 64'b0;
    end
  end

  always_ff @(posedge clk) begin
    mstatus_q <= mstatus_d;
    mie_q <= mie_d;
    mtvec_q <= mtvec_d;
    mcountinhibit_q <= mcountinhibit_d;
    mscratch_q <= mscratch_d;
    mepc_q <= mepc_d;
    mcause_q <= mcause_d;
    mtval_q <= mtval_d;
    mcycle_q <= mcycle_d;
    minstret_q <= minstret_d;
  end

`ifndef SYNTHESIS
  always_ff @(posedge clk) begin
    if (!rst) begin
      assert ($onehot0({trap_enter, mret, csr_commit}))
        else $fatal(1, "Exception entry, MRET and committed CSR writes must be mutually exclusive");
      assert (!trap_enter || !retire)
        else $fatal(1, "Exception entry must not coincide with instruction retirement");
      assert (!mret || retire)
        else $fatal(1, "MRET must coincide with retirement");
    end
  end
`endif
endmodule
