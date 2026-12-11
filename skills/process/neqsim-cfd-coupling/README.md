# neqsim-cfd-coupling

Link a NeqSim process simulation and engineering documents to a CFD study.

The skill has six layers, each usable on its own:

| Module | Purpose |
|---|---|
| `design_basis` | Merge P&ID, tag register, datasheet, plant-data and estimated inputs into one traceable design basis; report conflicts and missing fields before meshing |
| `boundary` | Turn a flashed NeqSim fluid into single-phase CFD boundary conditions, turbulence inlet state, flow regime and solver class |
| `multiphase` | Take both phases and the interfacial tension from one flash, derive the superficial and mixture quantities, and screen which multiphase model is defensible |
| `openfoam` | Write, run and read back a complete OpenFOAM case - steady single-phase RANS or transient volume of fluid - on pipe, duct or arbitrary imported geometry |
| `vessel_cooling` | Cool or heat water in an open vessel: NeqSim water and air properties, an air-side heat-flux model with evaporation, a conjugate natural-convection OpenFOAM case, and a well-mixed bound |
| `model` | Gate a CFD study on quality, fail closed on under-specified tonal aeroacoustic cases, and convert local-versus-bulk results into enhancement factors |

NeqSim and OpenFOAM are both optional. Without NeqSim the fluid state is supplied
directly; without OpenFOAM the case is still written, and the commands needed to
run it elsewhere are returned.

Tonal-noise requests first use `assess_aeroacoustic_readiness`. It rejects a
diagnostic run when source topology, actual internal geometry, synchronized
narrow-band spectra, event conditions, acoustic terminations, or required
structural boundaries are missing. A ready verdict specifies a transient
compressible LES/DES, acoustics, and optional structural workflow; the current
case writer does not generate that solver chain.

## Install and test

```bash
pip install -e ".[test]"
pytest
```

## Run the examples

```bash
python examples/pid_to_openfoam_case.py     # P&ID + tag register -> NeqSim -> steady case
python examples/multiphase_vof_case.py      # two-phase flash -> VOF case
python examples/explosion_workflow.py       # readiness gate -> PDRFoam module explosion/dispersion case -> verification, GCI
python examples/vessel_cooling_case.py      # glass of warm water in a room -> NeqSim properties -> conjugate cooling case
```

The first takes a line from a P&ID and a tag register, flashes the fluid in
NeqSim, derives boundary conditions, sizes the near-wall cell for a y+ target,
writes a complete OpenFOAM case, runs it when OpenFOAM is available, and converts
the solved wall shear into a mass-transfer enhancement factor.

The second flashes a wellstream into gas and liquid, reads the interfacial tension
straight out of NeqSim, screens whether volume of fluid is the right model, and
writes the transient two-phase case when it is.

The fourth is the buoyant case. A glass holds 51 ml of water at 40 °C in a 20 °C
room. NeqSim supplies IAPWS-IF97 water and SRK air properties; the skill builds
the heat loss from each surface, including evaporation, and prints the
well-mixed bound without any CFD. It then writes a two-region
`chtMultiRegionFoam` case and, where OpenFOAM is available, solves it and reads
back cooling times, the heat lost through each surface and the evaporated mass.
Set `VESSEL_COOLING_END_TIME_S` to shorten the run.

## Reference notebooks

Worked, executed versions of this workflow live in the NeqSim-Colab repository
under `notebooks/fluidflow/`:

- `pid_datasheet_to_cad_cfd_neqsim.ipynb` — P&ID and datasheets to CAD, mesh and CFD
- `neqsim_cadquery_gmsh_openfoam_workflow.ipynb` — CadQuery and Gmsh geometry chain
- `neqsim_openfoam_cfd.ipynb` — the minimal NeqSim-to-OpenFOAM coupling
- `neqsim_openfoam_compressor_inlet_wet_gas.ipynb` — wet gas at a compressor inlet
- `neqsim_openfoam_flashing_valve.ipynb` — flashing liquid across a valve

See `SKILL.md` for the engineering method, validation checklist and limitations.
