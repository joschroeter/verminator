import json5
import subprocess
from collections import defaultdict
from pathlib import Path

FAULT_PREFIX = {
    "stuck_at_1": "stuck1",
    "stuck_at_0": "stuck0",
    "bit_flip": "flip",
}

# ----------------- HELPERS -----------------
def assign_id(id_counter, function_name:str ) -> int:
    fault_id = id_counter[function_name]
    id_counter[function_name] += 1
    return fault_id

def cpp_value_expr(is_pointer: bool) -> str:
    return "x->aval" if is_pointer else "x"

def cpp_arg_type(width: int, sv_type: str):
    if is_two_state(sv_type):
        return cpp_type_from_width(width), False
    if width == 1:
        return "svLogic", False
    return "const svLogicVecVal*", True

def cpp_type_from_width(width: int) -> str:
    if width <= 8:
        return "uint8_t"
    elif width <= 16:
        return "uint16_t"
    elif width <= 32:
        return "uint32_t"
    elif width <= 64:
        return "uint64_t"
    else:
        raise ValueError(f"Unsupported width: {width}")
    
def generate_fault_behavior(fault_type: str, is_pointer: bool) -> str:
    val = cpp_value_expr(is_pointer)

    if fault_type in ("stuck_at_0", "stuck_at_zero"):
        return "return 0;"
    elif fault_type in ("stuck_at_1", "stuck_at_one"):
        return "return 1;"
    elif fault_type == "bitflip":
        return f"return ~{val};"
    else:
        return f"return {val};"
    
def generate_time_condition(time_windows):
    return " || ".join(
        f"(VL_TIME_Q() >= {start} && VL_TIME_Q() <= {end})"
        for start, end in time_windows
    )

def get_function_name(fault: str, width: int) -> str:
    if fault not in FAULT_PREFIX:
        raise ValueError(f"Unknown fault type: {fault}")
    return f"{FAULT_PREFIX[fault]}_{width}"

def is_two_state(sv_type: str) -> bool:
    return sv_type == "bit"

def match_target_components(signal: str, target: str) -> bool:
    return target in signal.split(".")

# ----------------- MAIN FUNCTIONALITIES -----------------
def generate_fault_model(function_map):
    OUT_DIR = Path("verminator/gen_dir")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_FILE = OUT_DIR / "faultModel.cpp"

    with OUT_FILE.open("w", encoding="utf-8") as f:
        # -------- Includes --------
        f.write("#include <svdpi.h>\n")
        f.write("#include <verilated.h>\n\n")

        # -------- Group by function name --------
        functions = defaultdict(list)
        for path, entries in function_map.items():
            for entry in entries:
                functions[entry["function_name"]].append(entry)

        # -------- Generate C++ per function --------
        for function_name, entries in functions.items():
            width = entries[0]["width"]
            sv_type = entries[0]["sv_type"]

            ret_type = cpp_type_from_width(width)
            arg_type, is_ptr = cpp_arg_type(width, sv_type)

            arg_decl = f"{arg_type} x"
            f.write(
                f'extern "C" {ret_type} {function_name}'
                f'(int id, svBit trigger, {arg_decl}) {{\n'
            )

            f.write("    switch (id)\n")
            f.write("    {\n")

            for entry in entries:
                case_id = entry["id"]
                time_windows = entry["time_windows"]
                fault_type = entry["fault_type"]

                behavior = generate_fault_behavior(fault_type, is_ptr)
                default_val = cpp_value_expr(is_ptr)

                f.write(f"    case {case_id}:\n")

                if time_windows:
                    condition = generate_time_condition(time_windows)
                    f.write(f"        if ({condition}) {{\n")
                    f.write(f"            {behavior}\n")
                    f.write("        } else {\n")
                    f.write(f"            return {default_val};\n")
                    f.write("        }\n")
                else:
                    f.write(f"        {behavior}\n")

            f.write("    default:\n")
            f.write(f"        return {cpp_value_expr(is_ptr)};\n")
            f.write("    }\n")
            f.write("}\n\n")
    

def inject_faults(): # Function that runs the fault injection simulations and relinks the fault models to the verilated code
    pass

def insert_hooks(cfg, verilator_bin): # Insert the necessary hooks into the verilated code for fault injection  
    src_files = [str(Path(file).resolve()) for file in cfg["input"]["hw_design"].get("design_files", [])]
    vlt_file = Path("verminator/gen_dir/verilatorCfg.vlt").resolve()
    fault_model = Path("verminator/gen_dir/faultModel.cpp").resolve()
    sim_files = [str(Path(file).resolve()) for file in cfg["input"]["hw_design"].get("simulation_files", [])]
    top_mod = cfg["input"]["hw_design"].get("top_module")
    add_Vflags = cfg["input"]["hw_design"].get("additional_verilator_flags", [])
    vflags = ["--cc", "--exe", "--build", "--debug", "--timing", "--Mdir", "verminator/dpiHooked"]
    vflags.extend(add_Vflags)
    cmd = [str(verilator_bin), *vflags, "--top-module", top_mod, *src_files, str(vlt_file), *sim_files, str(fault_model)]
    print(f"Inserting DPI-Hooks into the design: {' '.join(cmd)}")
    print("-" * 80)
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,         
        bufsize=1,         
        universal_newlines=True
    )
    for line in process.stdout:
        print(line, end="")
    process.wait()
    # Build firmware if necessary
    # Check for the fw build flag if it is set we need to have a source dir else return error
    build = cfg["input"]["fw"].get("build", False)
    if (build):
        print("[*] Building firmware...")

def generate_main_cpp(): # Generate the main.cpp file for the fault injection simulation if the top module needs to be injected
    pass

def generate_vlt(cfg):
    # TODOs: Wie kann ich die module in den tree.json bringen aktuell habe ich die da nicht ...
    #structure = get_structure(cfg)
    id_counter = defaultdict(int)
    dpi_hooks = []
    function_map = defaultdict(list)

    top_module = cfg["input"]["hw_design"]["top_module"]
    fault_cfg = cfg["simulation"].get("fault_injection")
    sim_duration = cfg["simulation"].get("max_cycles")
    fault_depth = fault_cfg.get("depth")

    match fault_depth:
        case "custom":
            target_cfgs = fault_cfg.get("targets", [])
            if not target_cfgs:
                raise ValueError("Custom fault injection requires at least one target defined!")

            for t in target_cfgs:
                path = t.get("path")
                fault_types = t.get("fault_types")
                expanded_fault_types = []
                for fault in fault_types:
                    if fault == "stuck_at":
                        expanded_fault_types.extend(["stuck_at_zero", "stuck_at_one"])
                    else:
                        expanded_fault_types.append(fault)
                rate = t.get("injection_rate")
                window = t.get("time_window")
                specific_signal = t.get("specific_signal", False)

                # -------- Validation --------
                if not path:
                    raise ValueError("Fault injection target missing 'path'")
                if top_module == path:
                    raise ValueError(
                        f"Error: top_module ('{top_module}') must not be equal "
                        f"to fault injection target ('{path}')"
                    )
                if not isinstance(fault_types, list) or not fault_types:
                    raise ValueError(f"{path}: fault_types must be a non-empty list")
                if rate is None or not (0.0 < rate <= 1.0):
                    raise ValueError(f"{path}: injection_rate must be in (0, 1]")
                if not isinstance(window, list) or not all(isinstance(w, list) and len(w) == 2 and w[0] < w[1] for w in window):
                    raise ValueError(f"{path}: time_window must be a list of [start, end] pairs")
                if sim_duration is not None:
                    max_end = max(w[1] for w in window)
                    if max_end > sim_duration:
                        print(f"Warning: Fault target '{path}' has time_window ending at {max_end}, "
                              f"which exceeds simulation duration {sim_duration}")

                # -------- Resolve target signals --------
                #if specific_signal:
                #    if path not in structure:
                #        raise ValueError(f"Signal '{path}' not found")
                #    resolved_signals = [path]
                #else:
                #    resolved_signals = [
                #        sig for sig in structure
                #        if match_target_components(sig, path)
                #    ]

                #resolved_signals = sorted(resolved_signals)

                #  -------- Assign function name + ID --------
                #for sig in resolved_signals:
                    width = t.get("width")
                    sv_type = t.get("svType")

                    for fault in expanded_fault_types:
                        function_name = get_function_name(fault, width)
                        hook_id = assign_id(id_counter, function_name)

                        dpi_hooks.append({
                            "callback": function_name,
                            "id": hook_id,
                            "var": path
                        })

                        # -------- Store function names --------
                        function_map[path].append({
                            "function_name": function_name,
                            "id": hook_id,
                            "time_windows": window,
                            "fault_type": fault,
                            "width": width,
                            "sv_type": sv_type
                        })
        case "short":
            print("Standard profile")
        case "medium":
            print("Medium profile")
        case "long":
            print("Long profile")
        case "extensive":
            print("Extensive profile")
        case _:
            raise ValueError(f"Unknown fault injection depth: {fault_depth}")
    # ----------------- Write vlt file -----------------
    OUT_DIR = Path("verminator/gen_dir")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_FILE = OUT_DIR / "verilatorCfg.vlt"
    with OUT_FILE.open("w", encoding="utf-8") as f:
        f.write("`verilator_config\n\n")
        for hook in dpi_hooks:
            line = f'insert_dpihook -callback "{hook["callback"]}" -id {hook["id"]} -var "{hook["var"]}"\n\n'
            f.write(line)

    print(f"Generated Verilator config: {OUT_FILE.resolve()}")
    return dpi_hooks, function_map

def run_golden(cfg, verilator_bin): # Run the first golden simulation to get a baseline
    # Build cpu
    # File path passt hier noch nicht so ganz
    src_files = [str(Path(file).resolve()) for file in cfg["input"]["hw_design"].get("design_files", [])]
    sim_files = [str(Path(file).resolve()) for file in cfg["input"]["hw_design"].get("simulation_files", [])]
    top_mod = cfg["input"]["hw_design"].get("top_module")
    add_Vflags = cfg["input"]["hw_design"].get("additional_verilator_flags", [])
    vflags = ["--cc", "--exe", "--build", "--debug", "--timing", "--Mdir", "golden"]
    vflags.extend(add_Vflags)

    # Check if there a multiple files ending on .sv or .v
    # If no then we do not need the top module specifically
    # If yes how should this be handled? Error or warning?
    cmd = [str(verilator_bin), *vflags, "--top-module", top_mod, *src_files, *sim_files]
    
    print(f"Running Verilator command: {' '.join(cmd)}")
    print("-" * 80)
    
    # Wenn debug gesetzt ist, live ausgeben
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,         
        bufsize=1,         
        universal_newlines=True
    )

    for line in process.stdout:
        print(line, end="")

    process.wait()
    # Sonst einfach result ausgeben mit nettem text!
    #result = subprocess.run(cmd, capture_output=True, text=True)
    #print(result.returncode)

    # Build firmware if necessary
    # Check for the fw build flag if it is set we need to have a source dir else return error
    build = cfg["input"]["fw"].get("build", False)
    if (build):
        print("[*] Building firmware...")
    # Run simulation
    #return result.returncode
