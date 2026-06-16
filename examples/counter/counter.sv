module counter (
    input logic clk, reset, en,
    output logic [63:0] count
);

    logic [63:0] count_reg;

    always @(posedge clk or posedge reset) begin
        if (reset) 
            count_reg <= 64'd0;
        else if(en)
            count_reg <= count_reg + 1;
    end

    assign count = count_reg;
    
endmodule