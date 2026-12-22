module chain #(parameter int N = 2) (input wire clk, input wire d, output wire q, output wire [N-1:0] tap);
  wire [N:0] c, m;
  assign c[0] = clk;
  assign m[0] = d;
  assign q = m[N];
  assign tap = m[N:1];
  for (genvar i = 0; i < N; i++) begin : gen_stages
    stage u_stage (.clk_i(c[i]), .d_i(m[i]), .clk_o(c[i+1]), .q_o(m[i+1]));
  end
endmodule
