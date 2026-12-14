// A module that does not parse: the lint test's error.
module broken (
    input logic a_i
);
  assign = a_i;
endmodule
