// A counter with one finding of each kind the lint test needs: an unused
// signal (waived in counter.vlt), a truncating assignment (a warning), and
// an instance of the vendor model, a black box.
module counter #(
    parameter int WIDTH = 4
) (
    input  logic             clock_i,
    input  logic             reset_i,
    output logic [WIDTH-1:0] count_o
);
  logic spare;
  logic [WIDTH:0] next;

  assign next = count_o + 1'b1;

  always_ff @(posedge clock_i) begin
    if (reset_i) count_o <= '0;
    else count_o <= next;
  end

  vendor_model u_vendor (.a_i(clock_i));
endmodule
