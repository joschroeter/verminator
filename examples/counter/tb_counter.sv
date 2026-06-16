module tb_counter (
    input logic clk, reset, enable,
    output logic [63:0] counter1,
    output logic [63:0] counter2,
    output logic [63:0] counter3,
    output logic [63:0] counter4,
    output logic [63:0] counter5
);

    controller uut(clk, reset, enable, counter1);
    controller uut1(clk, reset, enable, counter2);
    controller uut2(clk, reset, enable, counter3);
    controller uut3(clk, reset, enable, counter4);
    controller uut4(clk, reset, enable, counter5);

endmodule

module controller(
    input logic clk,
    input logic reset,
    input logic enable,
    output logic [63:0] counter_out
);

counter cut(.clk(clk), .reset(reset), .en(enable), .count(counter_out));

endmodule