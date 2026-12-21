create_clock -name clk -period 0.4 [get_ports clk]
set_max_transition 0.15 [current_design]
