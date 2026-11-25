package kv32_pkg;
  // Generated from config/platform.json into the external build directory.
  `include "kv32_config.svh"

  typedef enum logic [2:0] {
    PMA_FETCH = 3'd0, PMA_LOAD = 3'd1, PMA_STORE = 3'd2,
    PMA_LR = 3'd3, PMA_SC = 3'd4, PMA_AMO = 3'd5
  } pma_kind_t;

  typedef enum logic [1:0] {
    EVENT_RETIRE = 2'd0, EVENT_EXCEPTION = 2'd1, EVENT_INTERRUPT = 2'd2
  } event_kind_t;

  typedef struct packed {
    logic [31:0] addr;
    logic [31:0] wdata;
    logic [3:0] wstrb;
    logic [1:0] size;
    logic write;
    logic instr;
  } mem_req_t;

  typedef struct packed {
    logic [31:0] rdata;
    logic error;
  } mem_rsp_t;

  typedef struct packed {
    logic [31:0] addr;
    logic [1:0] size;
    pma_kind_t kind;
  } pma_req_t;

  typedef struct packed {
    event_kind_t kind;
    logic [63:0] order;
    logic [31:0] pc_before, pc_after;
    logic insn_valid;
    logic [31:0] insn;
    logic [4:0] rs1_addr, rs2_addr;
    logic [31:0] rs1_data, rs2_data;
    logic rd_write;
    logic [4:0] rd_addr;
    logic [31:0] rd_data;
    logic mem_valid;
    pma_kind_t mem_kind;
    logic [31:0] mem_addr;
    logic [3:0] mem_rmask, mem_wmask;
    logic [31:0] mem_rdata, mem_wdata;
    logic csr_valid;
    logic [11:0] csr_addr;
    logic csr_read, csr_write;
    logic [31:0] csr_rdata, csr_wdata;
    logic [31:0] trap_cause, trap_tval;
    logic [31:0] mstatus, mepc, mcause, mtval;
  } trace_t;
endpackage
