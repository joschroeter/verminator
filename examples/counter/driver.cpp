#include "Vtb_counter.h"
#include <verilated.h>
#include <cstdint>

#include <verilated_fst_c.h>

void drive_simulation(Vtb_counter* dut, VerilatedContext* ctx, VerilatedFstC* tracep, uint64_t max_time) {
    uint64_t sim_time = 0;
    dut->clk    = 0;
    dut->reset  = 0;
    dut->enable = 0;

    while (sim_time < max_time) {
        dut->clk = !dut->clk;
		if (sim_time < 50) {
			dut->reset = 1;
			dut->enable = 0;
		} else if (sim_time < 100) {
			dut->reset = 0;
			dut->enable = 0;
		} else {
			dut->reset = 0;
			dut->enable = 1;
		}
        dut->eval();
        if (!dut->eventsPending()) break;
        ctx->time(dut->nextTimeSlot());
        tracep->dump(sim_time);
        sim_time++;
    }
}
