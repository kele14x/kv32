# SPDX-License-Identifier: Apache-2.0
# KV32 on DE25-Nano: 50 MHz board clock.
create_clock -name clk50 -period 20.000 [get_ports CLOCK1_50]
derive_clock_uncertainty

# Asynchronous board inputs (keys) are synchronized inside the top level;
# LED/UART outputs are slow status signals.
set_false_path -from [get_ports {KEY[*]}]
set_false_path -to [get_ports {LEDR[*] UART_TX}]
