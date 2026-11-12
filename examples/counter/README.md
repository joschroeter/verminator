# Example: 5× 64-bit Counter

A complete, runnable Verminator example. It exercises most of the framework in one
config: single-signal targets, multi-signal combinations, width/sv_type
inheritance, combination-level and per-signal time windows, bit-level targeting
(`bit` / `bit_range`), FST waveforms, and the `cpp_driven` testbench mode.

---

## Files

| File | Role |
|---|---|
| `counter.sv` | The DUT: a simple 64-bit counter with an internal `count_reg`. |
| `tb_counter.sv` | Top module instantiating five counters via a `controller` wrapper. |
| `driver.cpp` | The C++ driver (`drive_simulation()`) that clocks the design and drives reset/enable. |
| `counter.toml` | The Verminator campaign config — the heart of the example. |
| `.gitignore` | Keeps generated results (`fi_results/`) out of version control. |

---

## The design

```
tb_counter                         (top module)
├── uut   : controller ── cut : counter ── count_reg [63:0] ─→ count [63:0]
├── uut1  : controller ── cut : counter ── count_reg [63:0] ─→ count [63:0]
├── uut2  : controller ── cut : counter ── count_reg [63:0] ─→ count [63:0]
├── uut3  : controller ── cut : counter ── count_reg [63:0] ─→ count [63:0]
└── uut4  : controller ── cut : counter ── count_reg [63:0] ─→ count [63:0]
```

Each of the five counters has:

- `count_reg` — the internal 64-bit register (where the count actually lives),
- `count` — the 64-bit output wire driven by `count_reg`.

So a fully-qualified path looks like `tb_counter.uut2.cut.count_reg`.

---

## Prerequisites

- Verminator installed (`pip install -e .` from the repo root).
- Verilator built with the DPI-hook extension, reachable via
  `input.hw.verilator_path`, `$VERILATOR_ROOT`, or `$PATH`. Get it from branch
  `pr-reopen` of
  **[hm-aemy/verilator](https://github.com/hm-aemy/verilator/tree/pr-reopen)**.

---

## Running it

From inside this directory:

**1. See what you can fault**

```bash
verminator run counter.toml --list-signals
```

This verilates the design and prints every injectable signal grouped by instance —
a good way to discover the exact paths to put in the config.

**2. Preview the campaign (no execution)**

```bash
verminator run counter.toml --dry-run
```

Prints the resolved run plan and the full fault matrix: every effect (a unique
signal × fault_type × window) and every run.

**3. Run the full campaign**

```bash
verminator run counter.toml --jobs 8
```

This verilates the golden model, generates the instrumentation, builds one
instrumented binary, runs the golden reference plus every fault run in parallel,
and writes a performance summary.

---

## What this campaign does

The config is built to show off as many features as possible.

### Single-signal targets

```toml
[[simulation.fault_injection.targets]]
name        = "count_reg_uut"
path        = "tb_counter.uut.cut.count_reg"
sv_type     = "logic"
width       = 64
fault_types = ["stuck_at_0", "stuck_at_1", "bit_flip"]
[[simulation.fault_injection.targets.time_windows]]
begin = 100
end   = 250
```

Each target produces **one run per `(fault_type × time_window)`**. This first
target lists three fault types, so it yields three single-signal runs, all
restricted to cycles 100–250. The second target adds one more run on a different
instance's output wire.

### Multi-signal combinations

A combination faults **several signals in one run**, each with its own fault type.

```toml
[[simulation.fault_injection.combinations]]
name = "dual_counter_corruption"
time_windows = [{ begin = 150, end = 300 }]      # combination-level default
signals = [
    { path = "tb_counter.uut.cut.count_reg",  fault_type = "bit_flip" },
    { path = "tb_counter.uut1.cut.count", fault_type = "stuck_at_1", width = 64, sv_type = "logic" },
]
```

This one combination demonstrates three things at once:

- **Combination-level window** — `time_windows` set on the combination applies to
  every signal that doesn't define its own. Here both signals fault during 150–300.
- **Inheritance** — `tb_counter.uut.cut.count_reg` is also a target above, so its
  `width`/`sv_type` are inherited and can be omitted on the combination signal.
- **Explicit declaration** — `tb_counter.uut1.cut.count` declares `width`/`sv_type`
  inline. That always works; a signal that is *not* a target must do it.

The second combination shows **staggered timing** — each signal gets its own
window, so the two faults are active at different times:

```toml
[[simulation.fault_injection.combinations]]
name = "staggered_counters"
signals = [
    { path = "tb_counter.uut2.cut.count_reg", fault_type = "bit_flip",   width = 64, sv_type = "logic", time_windows = [{ begin = 100, end = 200 }] },
    { path = "tb_counter.uut3.cut.count", fault_type = "stuck_at_0", width = 64, sv_type = "logic", time_windows = [{ begin = 400, end = 600 }] },
]
```

### Bit-level targeting

By default a fault hits the **whole** signal. Add `bit` (a single bit) or
`bit_range` (`[hi, lo]`) to restrict it to part of the signal — the two are
mutually exclusive and must fit inside `width`. This example puts both on the
otherwise-unused `uut4` instance:

```toml
# Single bit: hold bit 5 of uut4's register high during 100–250.
[[simulation.fault_injection.targets]]
name        = "count_reg_uut4_bit5"
path        = "tb_counter.uut4.cut.count_reg"
sv_type     = "logic"
width       = 64
fault_types = ["stuck_at_1"]
bit         = 5                 # mask 0x20, same callback fault_64

# Bit range: flip bits [15:8] of uut4's output during 100–250.
[[simulation.fault_injection.targets]]
name        = "count_out_uut4_byte1"
path        = "tb_counter.uut4.cut.count"
sv_type     = "logic"
width       = 64
fault_types = ["bit_flip"]
bit_range   = [15, 8]           # mask 0xff00, same callback fault_64
```

The selection never reaches the `.vlt`: the hook hands the whole 64-bit value to
`fault_64`, and each fault case applies its own mask. A signal path may
therefore carry several selections across the config, each as its own case.

### Resulting campaign

The config above produces **8 fault runs** plus the golden run:

| Run | Type | What it faults |
|---|---|---|
| `run_0000` | single | `uut.count_reg` stuck_at_0, 100–250 |
| `run_0001` | single | `uut.count_reg` stuck_at_1, 100–250 |
| `run_0002` | single | `uut.count_reg` bit_flip, 100–250 |
| `run_0003` | single | `uut1.count` bit_flip, 100–250 |
| `run_0004` | single | `uut4.count_reg` **bit 5** stuck_at_1, 100–250 |
| `run_0005` | single | `uut4.count` **bits [15:8]** bit_flip, 100–250 |
| `run_0006` | combo | `uut.count_reg` bit_flip + `uut1.count` stuck_at_1, both 150–300 |
| `run_0007` | combo | `uut2.count_reg` bit_flip 100–200 + `uut3.count` stuck_at_0 400–600 |

You can see this exact breakdown yourself with `--dry-run`.

---

## Outputs

After a run, results land in `fi_results/`:

```
fi_results/
├── 01_golden/build/          # netlist JSON
├── 02_generate/              # generated fault_config.vlt + .cpp
├── 03_hooked/build/Vtb_counter
└── 04_simulation/
    ├── golden/               # golden trace + perf.json
    ├── run_0000/ … run_0007/ # one dir per fault run (trace.fst + perf.json)
    ├── perf_summary.csv      # golden vs. average-FI + per-run timing
    └── campaign.json         # the full fault matrix
```

Open any `run_NNNN/trace.fst` in GTKWave to compare a faulted run against
`golden/`, or inspect `campaign.json` to see exactly how each run maps to its
hooks and case IDs.

---

## Notes & things to try

- **Time windows use simulation time** (`VL_TIME_Q()`), and the time base is
  driven by `driver.cpp`. If you change the clocking in the driver, adjust the
  window values accordingly. Keep stepping with `ctx->time(dut->nextTimeSlot())`:
  the extension schedules an evaluation event in every time step, and jumping
  over one aborts the simulation.
- **Fault the output wire vs. the register.** `count` (the wire) and `count_reg`
  (the register) behave differently under injection — try moving a target from one
  to the other.
- **Add more instances.** The design has five counters (`uut`…`uut4`); only some
  are used here. Add targets/combinations on the others to widen the campaign.
- **Try a 1-bit signal.** Use `--list-signals` to find the `en` port and fault it
  to see how Verminator handles width-1 signals. `clk` and `reset` do not work:
  the extension rejects clock and asynchronous-reset targets.