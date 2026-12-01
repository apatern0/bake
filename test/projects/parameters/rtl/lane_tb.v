`timescale 1ns/1ps
module lane_tb #(parameter bit WIDE = 0, parameter real RATIO = 1.0) ();
    lane #(.WIDE(WIDE)) dut();
    initial $display("WIDE=%0d RATIO=%0.2f", WIDE, RATIO);
endmodule
