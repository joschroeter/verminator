# Fault Injection Framework for Verilator

## Overview
This project provides a framework for **fault injection in hardware designs** using **Verilator** as the simulation backend.

Fault injection is implemented via **SystemVerilog DPI**, combined with a **custom Verilator extension** that automatically inserts the required DPI calls into the generated simulation model.

The framework aims to simplify and standardize fault injection experiments while remaining flexible and extensible.

---

## Architecture
The following diagram gives a high-level overview of the framework structure and workflowa (The state represented by this diagram can be found under the "minimalWorkingExample" branch):

![Framework Overview](docs/framework_overview.png)

> *(The image illustrates the interaction between Verilator, the generated DPI bindings, and the fault injection models.)*

---

## Key Technologies
- **Verilator** – cycle-accurate simulation of SystemVerilog designs
- **SystemVerilog DPI** – interface between SystemVerilog and C++
- **C++** – implementation of fault injection models and control logic

---

## Verilator Extension
Fault injection support is enabled by a custom Verilator extension that automatically injects the required DPI calls into the generated model.

📌 **Verilator Pull Request:**  
👉 *Link to GitHub Pull Request*  
`https://github.com/verilator/verilator/pull/6518`

---

## Current Features
The framework currently provides:

- Automatic generation of **Verilator configurations**
- Automatic generation of **C++ fault injection functions and models**
  - Used by SystemVerilog DPI calls
- Centralized control over fault injection logic

---

## Roadmap
Planned extensions and improvements include:

- **Wildcard support**
  - Define fault targets without explicitly listing every signal
- **Fault injection simulation depths**
  - `short` – quick sanity checks
  - `medium` – balanced coverage
  - `extensive` – exhaustive fault campaigns
- **Design comparison and analysis**
  - Automated comparison between the original (golden) design and faulty simulations

---

## Status
🚧 The framework is under active development.  
The current state in the represents a **stable baseline** for further extensions and experimentation.

---

## License
*(Add license information here)*

---

## Contact / Contributions
Contributions, ideas, and discussions are welcome.  
Please use GitLab issues and merge requests.
Welcome to Verminator, a framework for Fault-Injection-Simulation using Verilator.
