create_clock -name clk -period 2 [get_ports clk]
set_input_delay 0.5 -clock clk [get_ports d]
set_output_delay 0.5 -clock clk [get_ports {q tap*}]
