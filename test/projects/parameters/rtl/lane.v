`timescale 1ns/1ps
module lane #(parameter bit WIDE = 0, parameter NAME = "lane") (
    input  logic [WIDE ? 17 : 15:0] d,
    output logic [WIDE ? 17 : 15:0] q
);
    assign q = d;
endmodule
