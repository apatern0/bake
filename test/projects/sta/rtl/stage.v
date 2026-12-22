module stage(input clk_i, input d_i, output clk_o, output reg q_o);
  assign clk_o = clk_i;
  always @(posedge clk_i) q_o <= d_i;
endmodule
