`timescale 1ns/1ps
// A bench rendered by bake: it reads the bench block's parameters as a dict.
module bench_tb ();
//% set wide = BAKE_TOP_PARAMETERS.get("WIDE", 0)
    localparam int Columns = ${16 + 2 * wide};
    lane #(.WIDE(${wide})) dut();
endmodule
