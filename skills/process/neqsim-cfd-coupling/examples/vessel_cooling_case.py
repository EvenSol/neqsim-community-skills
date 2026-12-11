"""Buoyant example: a glass of warm water cooling in a room.

Run with::

    python examples/vessel_cooling_case.py

A small rounded glass holds about 50 ml of water at 40 C in a 20 C room. How long
until it is at room temperature, and where does the heat go?

NeqSim supplies the water and air properties. The skill turns them into an
air-side heat-flux model with evaporation and a conjugate natural-convection
OpenFOAM case, and gives a well-mixed estimate that bounds the CFD answer. The
case is written whether or not OpenFOAM is installed, and solved when it is.

Set ``VESSEL_COOLING_END_TIME_S`` to shorten the simulated time (the full hour
takes roughly fifteen minutes of computing on the coarse mesh used here).
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from cfd_coupling import (
    SODA_LIME_GLASS,
    Ambient,
    NeqSimWaterAir,
    ReferenceWaterAir,
    VesselCoolingCase,
    VesselGeometry,
    VesselMesh,
    read_vessel_cooling_results,
)

logging.basicConfig(level=logging.WARNING)

# 1. Geometry, measured off a photograph and therefore an assumption -------------
glass = VesselGeometry.tumbler(
    bottom_radius_m=0.024,
    widest_radius_m=0.038,
    widest_height_m=0.035,
    rim_radius_m=0.033,
    height_m=0.070,
    liquid_depth_m=0.018,
    wall_thickness_m=0.0025,
    base_thickness_m=0.009,
)

# 2. The room. Humidity is an assumption and it matters: record it. -------------
room = Ambient(temperature_c=20.0, relative_humidity=0.40)

# 3. Fluid properties from NeqSim ------------------------------------------------
try:
    properties = NeqSimWaterAir(room.pressure_pa)
    print("Water (IAPWS-IF97) and air (SRK) properties taken from NeqSim.")
except RuntimeError as error:
    properties = ReferenceWaterAir(room.pressure_pa)
    print(f"NeqSim unavailable ({error}).")
    print("Using published correlations instead; do not report these as NeqSim.")

# 4. The case ---------------------------------------------------------------------
case = VesselCoolingCase(
    geometry=glass,
    ambient=room,
    liquid_temperature_c=40.0,
    wall_temperature_c=40.0,
    wall_material=SODA_LIME_GLASS,
    properties=properties,
    end_time_s=float(os.environ.get("VESSEL_COOLING_END_TIME_S", "3600")),
    mesh=VesselMesh.for_geometry(glass, radial_cells=45),
)

print(
    f"\nLiquid: {glass.liquid_volume_m3 * 1e6:.1f} ml, {case.liquid_mass_kg * 1e3:.1f} g; "
    f"glass: {case.wall_mass_kg * 1e3:.0f} g"
)
water = properties.liquid(40.0)
print(
    f"Water at 40 C: {water.density_kg_per_m3:.1f} kg/m3, "
    f"{water.viscosity_pa_s * 1e3:.3f} mPa.s, "
    f"{water.thermal_conductivity_w_per_m_k:.3f} W/mK, "
    f"{water.heat_capacity_j_per_kg_k:.0f} J/kgK"
)
print(f"Liquid Rayleigh number: {case.liquid_rayleigh:.2e} (laminar below 1e9)")

surface = case.flux_tables["freeSurface"].rows
start = case.flux_tables["freeSurface"].value(40.0)
index = int(40.0 - case.flux_tables["freeSurface"].start_temperature_c)
print(
    f"Free surface at 40 C loses {start:.0f} W/m2: "
    f"{surface[index].evaporation_w_per_m2:.0f} evaporation, "
    f"{surface[index].convection_w_per_m2:.0f} convection, "
    f"{surface[index].radiation_w_per_m2:.0f} radiation"
)
for warning in case.validity_warnings():
    print(f"WARNING: {warning}")

# 5. Well-mixed bound: no CFD needed ---------------------------------------------
estimate = case.lumped_estimate()
print("\nWell-mixed limit (fastest cooling the air side allows):")
for target in (35.0, 30.0, 25.0, 22.0, 20.0):
    reached = estimate.time_to_temperature(target)
    text = (
        f"after {reached / 60:.1f} min"
        if reached is not None
        else "not reached in the simulated time"
    )
    print(f"  {target:.0f} C {text}")

# 6. Write and, where OpenFOAM is available, solve --------------------------------
case_dir = Path(tempfile.mkdtemp(prefix="vessel_cooling_")) / "case"
written = case.write(case_dir)
print(f"\nWrote {len(written)} files to {case_dir}")
print(
    f"Mesh: {case.mesh.liquid_cells} liquid and {case.mesh.wall_region_cells} wall cells"
)

outcome = case.run(case_dir)
print(f"Run: {outcome.status} - {outcome.message}")

if outcome.status == "completed":
    results = read_vessel_cooling_results(case_dir)
    final = results.at(results.end_time_s)
    print(f"\nCFD result after {results.end_time_s / 60:.1f} min:")
    print(
        f"  water {final['liquid_mean_c']:.2f} C, surface "
        f"{final['surface_mean_c']:.2f} C, glass {final['wall_mean_c']:.2f} C"
    )
    for target in (35.0, 30.0, 25.0, 22.0, 20.0):
        reached = results.time_to_liquid_temperature(target)
        bound = estimate.time_to_temperature(target)
        if reached is None:
            continue
        note = f" (well-mixed bound {bound / 60:.1f} min)" if bound is not None else ""
        print(f"  {target:.0f} C after {reached / 60:.1f} min{note}")
    print(f"  heat lost: {results.total_heat_lost_j / 1e3:.2f} kJ")
    for name, joules in sorted(results.heat_lost_j.items(), key=lambda item: -item[1]):
        if name != "liquid_to_wall":
            print(f"    {name:12s} {joules:8.0f} J")
    if results.evaporated_mass_kg is not None:
        print(f"  evaporated: {results.evaporated_mass_kg * 1e3:.2f} g")
    print(f"  peak liquid speed: {max(results.max_velocity_m_per_s) * 1e3:.1f} mm/s")
