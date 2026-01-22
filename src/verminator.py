#!/usr/bin/env python3
# src/vermilator.py
import argparse
import sys
from core.config import load_config, validate_config, validate_schema
from core.pipeline import generate_vlt, insert_hooks, inject_faults, generate_fault_model
from core.sanity import check_verilator_path

def parse_args():
        parser = argparse.ArgumentParser(description="Verminator - Verilator-based Fault Injection Framework")
        parser.add_argument("--config", type=str, help="Path to JSON configuration file", required=True)
        parser.add_argument("--run-example", help="Run provided example", required=False)
        parser.add_argument("--debug", help="Enabled debug output", required=False)
        # Enter random possibility with a number to select the amount of signals randomly from the Data
        # Also enter this in the config file?
        return parser.parse_args()

def main():
    # Necessary inputs by the user:
    # - Files that are necessary to build the simulation (.v files, testbenches, etc.)
    # - Special Flags for the verilator call (standard flags will be provided by default)
    # - Top module name if there is not clear which .v file contains the top module (necessary for verilator)
    # - Definition of the FI analysis the should be done (which signals/model parts, what kind of faults, when, how often, etc.)    
    # - What kind of statistics/analysis should be done and dumped for the user
    # Enable the provision for these inputs via the command line or via a configuration file (similar to verilator maybe?)
    # In which format should this configuration be provided? YAML/INI(.ini/.cfg)/JSON/TOML?

    # Do some sanity checks for Verilator path, the environment, etc.
    # Check for a config file or command line arguments and parse them accordingly

    # CONFIG PARSING
    args = parse_args()    

    # 1. Load configuration
    cfg = load_config(args.config)
    validate_schema(cfg)
    validate_config(cfg)
    
    # 2. Sanity check for Verilator path
    verilator_cfg = cfg["input"]["hw_design"].get("verilator_path")
    verilator_bin = check_verilator_path(verilator_cfg)
    #check_verilator_version(verilator_bin)
    print(f"[OK] Using Verilator: {verilator_bin}")


    ############
    # GENERATION
    ############
    # Generate the .vlt file from the data provided by the golden simulation
    # Use the .json file maybe instead of the dump signal file to be more in line with the stuff mentioned in the PR
    # The .vlt file should take the defined signals/model parts from the user input into account as well as the instrumentable signals 
    # displayed in the .json file 
    dpi_hooks, function_map = generate_vlt(cfg)
    generate_fault_model(function_map)

    # Then instrument all signals defined in the .vlt file in the original module
    # Probably just run somthing similar to the golden simulation verilator verilation call again with additional flags to enable instrumentation
    # or other necessary flags/options.
    insert_hooks(cfg, verilator_bin)

    # Generate the test cases using the definition of the fi analysis
    # From the test cases generate different FI scenario .cpp files that can be linked with the verilated model to build the FI simulator.
    # Additionally check if we can reuse the main.cpp file generated from the golden simulation as basis for generating the simulator with fault injection logic.
    # Check if this file needs to be modified or can be used as is and therefore no generation/modification of the file is needed.

    ############
    # SIMULATION
    ############
    # Relink the instrumented model with the generated FI scenario .cpp file containing the fault injection logic
    inject_faults()
    # Run the simulation with verilator using the original model and the generated
    # test cases


    ##########
    # ANALYSIS
    ##########
    # Analyze the difference between the original and faulty simulations
    
    # Generate somekind of report or summary of the analysis
    
    pass

if __name__ == "__main__":
    main()