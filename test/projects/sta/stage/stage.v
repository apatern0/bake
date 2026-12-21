module stage(clk_i, d_i, clk_o, q_o);
  input clk_i, d_i;
  output clk_o, q_o;
  wire n1, clk_ff;
  assign clk_o = clk_i;
  BUF u_buf (.A(d_i), .Y(n1));
  BUF u_clk (.A(clk_i), .Y(clk_ff));
  DFF u_ff (.D(n1), .CK(clk_ff), .Q(q_o));
endmodule
