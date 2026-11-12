# Verminator

**Automated fault-injection campaigns for Verilator RTL simulations.**

Verminator orchestrates fault-injection (FI) campaigns against Verilator
simulations. You describe *what* signals to fault and *how* in a single TOML file;
Verminator verilates your design, generates the instrumentation, builds one
simulation binary, and runs every fault scenario in parallel — collecting traces
and performance data for each.

> Verminator orchestrates the campaign. The actual fault injection at runtime is
> performed by a companion Verilator **DPI extension**, which Verminator generates
> the configuration and C++ hooks for.

---

## Features

- **Single-file config** — one `verminatorConfig.toml` describes the whole campaign.
- **Single-signal targets** — fault one signal at a time across fault types and
  time windows.
- **Multi-signal combinations** — inject several signals together in one run,
  each with its own fault type and (optionally) its own timing.
- **Fault types** — bit-flip, stuck-at-0, stuck-at-1, with optional time windows.
- **Bit-level targeting** — fault the whole signal, a single bit or a bit range.
- **Leaf-level signal discovery** — `--list-signals` resolves struct members,
  unpacked-array elements, signals and instances inside generate blocks,
  interface signals and signals of the top module, each with the runtime path
  used to activate it. Clocks and asynchronous resets are left out.
- **Random campaigns** — draw single targets and combinations at random from the
  discovered signals (`--random-*`, `--fill-*`).
- **Parallel execution** — every fault run is a separate process; scales across
  all your cores.
- **Three testbench modes** — auto-generated driver, your own C++ driver, or a
  SystemVerilog-driven testbench.
- **Waveforms + perf** — FST/VCD traces and a per-run performance summary.

---

## How it works

```
1. Verilate golden   ->  discover the design's signal tree (no simulation)
2. Generate          ->  fault_config.vlt, faultModel.cpp, sim_main.cpp
3. Build hooked      ->  one instrumented V<top> binary
4. Run campaign      ->  golden run, then all fault runs in parallel
5. Summarise         ->  perf_summary.csv
```

Results land in a structured directory:

```
<results_dir>/
├── 01_golden/build/          # netlist JSON
├── 02_generate/              # generated .vlt + .cpp
├── 03_hooked/build/V<top>    # the instrumented binary
└── 04_simulation/
    ├── golden/               # golden trace + perf.json
    ├── run_0000/  run_0001/  # one dir per fault run
    ├── perf_summary.csv
    └── campaign.json         # full fault matrix metadata
```

---

## Requirements

- **Python 3.11+** (uses `tomllib`)
- **Verilator** built with the DPI-hook extension — branch `pr-reopen` of
  **[hm-aemy/verilator](https://github.com/hm-aemy/verilator/tree/pr-reopen)**
  (the upstream pull request is pending)
- Python packages: `pydantic`, `typer`

Verminator finds Verilator in this order:

1. `input.hw.verilator_path` in your config
2. `$VERILATOR_ROOT/bin/verilator`
3. `verilator` on your `$PATH`

---

## Installation

```bash
git clone https://github.com/hm-aemy/verminator
cd verminator
python -m venv .venv && source .venv/bin/activate
pip install -e .
```

---

## Quick start

1. Discover what you can fault:

   ```bash
   verminator run verminatorConfig.toml --list-signals
   ```

2. Preview the campaign without running anything:

   ```bash
   verminator run verminatorConfig.toml --dry-run
   ```

3. Run the full campaign (parallel):

   ```bash
   verminator run verminatorConfig.toml --jobs 8
   ```

---

## Configuration

A minimal `verminatorConfig.toml`:

```toml
[input.hw]
top_module    = "tb_counter"
design_files  = ["rtl/counter.sv", "tb/tb_counter.sv"]

[simulation]
tb_mode        = "cpp_driven"     # auto | cpp_driven | sv_driven
driver_file    = "tb/driver.cpp"  # required for cpp_driven
timeout_cycles = 1000
seed           = 42

[simulation.waveform]
enabled = true
format  = "fst"                   # fst | vcd

[simulation.fault_injection]
depth = "custom"                  # "custom" or "random"

# --- Single-signal target ---
[[simulation.fault_injection.targets]]
name        = "counter_register"
path        = "tb_counter.uut.cut.count_reg"
sv_type     = "logic"
width       = 64
fault_types = ["bit_flip", "stuck_at_0"]
time_windows = [{ begin = 100, end = 250 }]   # optional; omit = whole sim

# --- Multi-signal combination ---
[[simulation.fault_injection.combinations]]
name = "reg_and_count"
# Optional: one time window for the whole combination (applies to every signal
# that does not define its own). Omit for whole-simulation injection.
time_windows = [{ begin = 100, end = 250 }]
signals = [
    # count_reg is also a [[targets]] above, so width/sv_type are inherited.
    { path = "tb_counter.uut.cut.count_reg", fault_type = "bit_flip" },
    # count is NOT a target, so it must declare width/sv_type itself.
    { path = "tb_counter.uut1.cut.count",    fault_type = "stuck_at_0", width = 64, sv_type = "logic" },
]

[output]
results_dir = "results/"
```

### How runs are generated

- **Each target** produces one run per `(fault_type x time_window)`, each faulting
  that single signal.
- **Each combination** produces **one** run that faults *all* its signals in the
  same run, each with its own fault type.

### Combination signal details

**`width` / `sv_type` are required, but can be inherited.** Every combination
signal needs a width and SV type. You can either:

- declare them inline on the signal (always works), or
- omit them — Verminator then inherits them from a `[[targets]]` entry with the
  **same path**.

If a signal is neither given inline values nor has a matching target, the build
fails with a clear error. (In the example above, `count_reg` inherits from its
target; `count` has no target, so it declares `width`/`sv_type` itself.)

**Timing is flexible.** Faults in a combination do *not* have to happen at the
same instant. The time window is resolved per signal:

1. a signal's own `time_windows` wins, else
2. the combination-level `time_windows` applies, else
3. the fault runs for the whole simulation.

So you can fault the whole combination within one shared window (set it once at
the combination level), stagger each signal independently (give each its own
window), or mix both (combination default + per-signal overrides):

```toml
# Staggered: each signal faults in its own window
[[simulation.fault_injection.combinations]]
name = "staggered"
signals = [
    { path = "...count_reg", fault_type = "bit_flip",   width = 64, sv_type = "logic", time_windows = [{ begin = 100, end = 250 }] },
    { path = "...count",     fault_type = "stuck_at_0", width = 64, sv_type = "logic", time_windows = [{ begin = 300, end = 500 }] },
]
```

### Bit-level targeting (optional)

By default a fault is applied to the **whole signal**. To restrict a fault to a
single bit or a contiguous bit range, add `bit` or `bit_range` to a target or a
combination signal (they are mutually exclusive):

```toml
# Fault only bit 5 of the register
[[simulation.fault_injection.targets]]
path        = "tb_counter.uut.cut.count_reg"
sv_type     = "logic"
width       = 64
fault_types = ["stuck_at_1"]
bit         = 5                 # single bit

# Fault only bits [15:8]
[[simulation.fault_injection.targets]]
path        = "tb_counter.uut1.cut.count_reg"
sv_type     = "logic"
width       = 64
fault_types = ["bit_flip"]
bit_range   = [15, 8]           # [hi, lo]
```

Notes:

- **Omit both** `bit` and `bit_range` to fault the entire signal (the default,
  and the common case).
- `bit` / `bit_range` must fit inside `width` (`0 <= lo <= hi < width`).
- One signal path may carry **several** selections, for example a whole-signal
  flip in one run and a single-bit stuck-at in another. Each selection becomes
  its own fault case.
- The selection never reaches `fault_config.vlt`: the hook always hands the
  whole signal to the callback, and the generated `faultModel.cpp` applies the
  selection as a bit mask. See
  [How the DPI callback signature is derived](#how-the-dpi-callback-signature-is-derived).

### Random campaigns (optional)

Instead of listing targets by hand, Verminator can draw them at random from the
signals found by the golden verilation:

```bash
verminator run verminatorConfig.toml --list-random-signals   # what can be drawn
verminator run verminatorConfig.toml --random-signals 10     # 10 random single-signal runs
verminator run verminatorConfig.toml --random-mix 6          # half signals, half combinations
verminator run verminatorConfig.toml --fill-signals 20       # keep the config's targets, add random ones up to 20
```

Set `depth = "random"` to make the config itself random; the generator is tuned
in `[simulation.fault_injection.random]`:

| Key | Default | Meaning |
|---|---|---|
| `internal_only` | `true` | Draw only internal signals; `false` also allows ports. |
| `kind` | `"signals"` | What `depth = "random"` generates: `signals`, `combs` or `mix`. |
| `count` | – | How many items `depth = "random"` generates (or pass a `--random-*` flag). |
| `fault_types` | all three | Pool the fault type of a random signal is drawn from. |
| `min_window` / `max_window` | `1` / `0` | Window length in cycles; `max_window = 0` means the whole simulation. |
| `min_combo_size` / `max_combo_size` | `2` / `4` | Signals per random combination (at most 4). |

`--dry-run` cannot be combined with random generation; inspect the candidates
with `--list-random-signals` instead.

### Testbench modes

| Mode | You provide | Verminator generates |
|---|---|---|
| `auto` | nothing | `sim_main.cpp` **and** a `driver.cpp` template to fill in |
| `cpp_driven` | a `driver.cpp` with `drive_simulation()` | `sim_main.cpp` |
| `sv_driven` | a self-driving SV testbench | `sim_main.cpp` (event loop) |

For `auto`/`cpp_driven`, your `drive_simulation()` has this shape (with waveforms):

```cpp
void drive_simulation(V<top>* dut, VerilatedContext* ctx,
                      <TraceClass>* tracep, uint64_t max_time);
```

(without waveforms, the `tracep` argument is dropped).

The extension's evaluation trigger schedules an event in every time step
(`--dpihook-trigger-step`, default 1). A C++ driver therefore has to step from
one scheduled time slot to the next with `ctx->time(dut->nextTimeSlot())`, as
`examples/counter/driver.cpp` does. Jumping over time slots aborts the
simulation with "Missed a time slot?".

---

## CLI reference

```
verminator run <config> [options]
verminator validate <config>
verminator example <name>
```

**`run` options**

| Flag | Description |
|---|---|
| `--output-dir PATH` | Override the results directory. |
| `--dry-run` | Validate and print the plan; execute nothing. |
| `--list-signals` | Verilate, list injectable signals with their runtime path, exit. |
| `--list-random-signals` | List the signals random generation can draw from, exit. |
| `--random-signals N` | Replace the config with N random single-signal targets. |
| `--random-combs N` | Replace the config with N random combinations. |
| `--random-mix N` | Replace the config with N random items, half signals, half combinations. |
| `--fill-signals N` | Keep the config's targets and add random signals up to N items. |
| `--fill-combs N` | Keep the config's items and add random combinations up to N items. |
| `--fill-mix N` | Keep the config's items and add random signals and combinations up to N items. |
| `--internal-only` / `--all-signals` | Override `random.internal_only`. |
| `--jobs, -j N` | Number of parallel fault runs (default: CPU count). |
| `--debug` | Verbose output. |

---

## Outputs

- **`04_simulation/run_NNNN/trace.fst`** — waveform per fault run.
- **`04_simulation/run_NNNN/perf.json`** — timing per run.
- **`04_simulation/perf_summary.csv`** — golden vs. average-FI plus per-run detail.
- **`04_simulation/campaign.json`** — the full fault matrix (effects + runs).

---

## How the DPI callback signature is derived

Verminator generates **two** artifacts that must agree on a single C ABI: the
`fault_config.vlt` hook directives (consumed by the Verilator DPI-hook
extension) and the `faultModel.cpp` callback definitions. Every hooked signal
gets one directive, and every callback signature gets one callback:

```
insert_dpihook -callback "fault_<w>" -var "<top.inst.signal>"
```

```cpp
<ret> fault_<w>(int id, svBit trigger, <value>)
```

`id` is the fault case selected for the run. Whole-signal, single-bit and
bit-range faults all use this one callback; each case applies its own mask
(flip `^ mask`, stuck-at-0 `& ~mask`, stuck-at-1 `| mask`). The name encodes
what determines the signature: `fault_<w>` for 4-state vectors, `fault_<w>_bit`
for 2-state vectors and `fault_int` / `fault_byte` / ... for integer atoms, so
an `int` and a `logic [31:0]` in one campaign never share a callback.

Verminator reproduces what the extension declares in the generated
`V<top>__Dpi.h`, and `faultModel.cpp` includes that header, so a callback whose
signature differs fails to compile instead of linking with a mismatched ABI:

| Signal | `<ret>` | `<value>` |
|---|---|---|
| `logic`/`reg`/`wire`, width 1 | `svBit` | `svLogic` |
| `logic`/`reg`/`wire`, width 2–8 | `char` | `const svLogicVecVal*` |
| `logic`/`reg`/`wire`, width 9–16 | `short` | `const svLogicVecVal*` |
| `logic`/`reg`/`wire`, width 17–32 | `int` | `const svLogicVecVal*` |
| `logic`/`reg`/`wire`, width 33–64 | `long long` | `const svLogicVecVal*` |
| `bit`, width 2–64 | `char` / `short` / `int` / `long long` | `const svBitVecVal*` |
| `byte` / `shortint` / `int` / `longint` | same C type | passed by value |
| any, width > 64 | `void`, result in a leading `<vec>* result` argument | `const <vec>*` (`svLogicVecVal` / `svBitVecVal`) |

Packed values arrive as a pointer; the generated body reads `.aval` (or the
`bit` words) into a `uint64_t` before applying the fault, or masks the result
word by word above 64 bits.

---

## Current status

Verminator is under active development. What works today:

- Golden verilation and leaf-level signal discovery (struct members, array
  elements, generate blocks and instances in them, interfaces, top module)
- Targets of any hookable type and width, including wider than 64 bits and
  integer atoms; several elements of one array in one campaign
- Custom-depth campaigns (single targets + multi-signal combinations)
- Random campaigns (`depth = "random"`, `--random-*`, `--fill-*`)
- Whole-signal, single-bit (`bit`) and bit-range (`bit_range`) targeting
- Bit-flip / stuck-at-0 / stuck-at-1 with time windows
- Parallel per-run execution
- Waveforms and performance summary

Planned / not yet implemented:

- Depth presets (`minimal` / `medium` / `extensive`) — only `custom` and
  `random` work now
- Analysis layer: golden-vs-injected diff and fault classification
- `random` fault type
- In-pipeline firmware build (CMake / custom commands)

Current limitations (mostly those of the extension):

- Clocks and asynchronous resets cannot be targets: the extension rejects a
  signal read in a sensitivity list, including `always @(a or b)`. Discovery
  leaves them out; random generation additionally skips names containing `clk`,
  `clock`, `rst` or `reset`.
- Not supported by the extension: arrayed module instances (`u[0]`, arrays of
  interfaces work), member paths inside a generate block (`lane[0].s.a`; the
  whole `lane[0].s` works), members of array elements (`arr[1].b`), elements
  of multi-dimensional unpacked arrays, and `real`, `string`, `time` or `event`
  signals.
- Discovery does not list memories (arrays of more than 1024 words) or arrays
  of unpacked aggregates; a single word can still be configured as `mem[k]`.
- Signals of the top module are listed but not drawn by random generation,
  since the top module is usually the testbench.

---

## License

TBD.