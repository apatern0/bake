create_clock -name clk -period 2 [get_ports clk_i]
# The clock outside the block, late by the tree of its parent
create_clock -name vclk -period 2
set_clock_latency 0.3 [get_clocks vclk]
set_input_delay 0.5 -clock vclk [get_ports d_i]
set_output_delay 0.5 -clock vclk [get_ports q_o]
