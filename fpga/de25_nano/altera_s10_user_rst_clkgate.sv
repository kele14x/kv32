// SPDX-License-Identifier: Apache-2.0
// Agilex 5 Reset Release IP wrapper.
// ninit_done remains high until the whole FPGA fabric enters user mode.
module altera_s10_user_rst_clkgate (
  output logic ninit_done
);

`ifdef QUARTUS_SYNTH
  altera_agilex_config_reset_release_endpoint reset_release_endpoint (
    .conf_reset(ninit_done)
  );
`else
  // Generic simulation/generic-synthesis model: fabric already in user mode.
  assign ninit_done = 1'b0;
`endif

endmodule
