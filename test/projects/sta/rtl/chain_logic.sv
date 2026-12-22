module chain(input wire clk, input wire d, output wire q);
  wire m;
  stage u_a (.clk_i(clk), .d_i(d), .clk_o(), .q_o(m));
  assign q = ~m;
endmodule
