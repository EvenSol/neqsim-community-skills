import json
import math
import shlex
import sys
from pathlib import Path

import pytest
from cfd_coupling import (
    SODA_LIME_GLASS,
    STAINLESS_STEEL_304,
    Ambient,
    FluxTable,
    NeqSimWaterAir,
    ReferenceWaterAir,
    RunStep,
    VesselCoolingCase,
    VesselGeometry,
    VesselMesh,
    fit_liquid_polynomials,
    free_surface_flux,
    read_vessel_cooling_results,
    vertical_wall_flux,
)
from cfd_coupling import vessel_cooling as module

ROOM = Ambient(temperature_c=20.0, relative_humidity=0.40)


@pytest.fixture
def tumbler() -> VesselGeometry:
    return VesselGeometry.tumbler(
        bottom_radius_m=0.024,
        widest_radius_m=0.038,
        widest_height_m=0.035,
        rim_radius_m=0.033,
        height_m=0.070,
        liquid_depth_m=0.018,
        wall_thickness_m=0.0025,
        base_thickness_m=0.009,
    )


@pytest.fixture
def case(tumbler) -> VesselCoolingCase:
    return VesselCoolingCase(
        geometry=tumbler,
        ambient=ROOM,
        liquid_temperature_c=40.0,
        properties=ReferenceWaterAir(),
    )


# ------------------------------------------------------------------- geometry


def test_cylinder_volume_and_areas_are_exact() -> None:
    beaker = VesselGeometry.cylinder(
        inner_radius_m=0.03,
        height_m=0.10,
        liquid_depth_m=0.06,
        wall_thickness_m=0.002,
        base_thickness_m=0.004,
    )

    assert beaker.liquid_volume_m3 == pytest.approx(math.pi * 0.03**2 * 0.06)
    assert beaker.free_surface_area_m2 == pytest.approx(math.pi * 0.03**2)
    assert beaker.dry_inner_wall_area_m2 == pytest.approx(2 * math.pi * 0.03 * 0.04)
    assert beaker.base_area_m2 == pytest.approx(math.pi * 0.032**2)
    side = 2 * math.pi * 0.032 * (0.10 + 0.004)
    rim = math.pi * (0.032**2 - 0.03**2)
    assert beaker.outer_wall_area_m2 == pytest.approx(side + rim)
    wall = math.pi * (0.032**2 - 0.03**2) * 0.10 + math.pi * 0.032**2 * 0.004
    assert beaker.wall_volume_m3 == pytest.approx(wall)


def test_tumbler_profile_bulges_then_closes(tumbler) -> None:
    assert tumbler.inner_radius(0.0) == pytest.approx(0.024)
    assert tumbler.inner_radius(0.035) == pytest.approx(0.038)
    assert tumbler.inner_radius(0.070) == pytest.approx(0.033)
    assert tumbler.inner_radius(1.0) == pytest.approx(0.033)
    assert tumbler.free_surface_radius_m == pytest.approx(0.03470, abs=2e-5)
    assert tumbler.liquid_volume_m3 * 1e6 == pytest.approx(51.3, abs=0.1)


@pytest.mark.parametrize(
    "profile",
    [
        ((0.0, 0.03),),
        ((0.01, 0.03), (0.1, 0.03)),
        ((0.0, 0.03), (0.0, 0.04)),
        ((0.0, 0.0), (0.1, 0.03)),
    ],
)
def test_bad_profiles_are_rejected(profile) -> None:
    with pytest.raises(ValueError):
        VesselGeometry(
            profile=profile,
            liquid_depth_m=0.005,
            wall_thickness_m=0.002,
            base_thickness_m=0.004,
        )


def test_brim_full_vessel_is_rejected() -> None:
    with pytest.raises(ValueError, match="below the rim"):
        VesselGeometry.cylinder(
            inner_radius_m=0.03,
            height_m=0.10,
            liquid_depth_m=0.10,
            wall_thickness_m=0.002,
            base_thickness_m=0.004,
        )


# ----------------------------------------------------------------- properties


def test_reference_water_and_air_match_handbook_values() -> None:
    reference = ReferenceWaterAir()

    water = reference.liquid(20.0)
    assert water.density_kg_per_m3 == pytest.approx(998.2, abs=0.1)
    assert water.viscosity_pa_s == pytest.approx(1.002e-3, rel=0.01)
    assert water.thermal_conductivity_w_per_m_k == pytest.approx(0.598, rel=0.01)
    assert water.heat_capacity_j_per_kg_k == pytest.approx(4182.0, rel=0.002)
    assert water.prandtl == pytest.approx(7.0, rel=0.03)

    air = reference.air(20.0)
    assert air.density_kg_per_m3 == pytest.approx(1.204, rel=0.005)
    assert air.viscosity_pa_s == pytest.approx(1.82e-5, rel=0.01)
    assert air.thermal_conductivity_w_per_m_k == pytest.approx(0.0257, rel=0.01)

    assert reference.saturation_pressure_pa(20.0) == pytest.approx(2339.0, rel=0.002)
    assert reference.saturation_pressure_pa(40.0) == pytest.approx(7385.0, rel=0.002)
    assert reference.latent_heat_j_per_kg(40.0) == pytest.approx(2.4064e6, rel=0.002)


def test_polynomial_fit_recovers_a_known_polynomial() -> None:
    xs = [280.0 + i for i in range(40)]
    ys = [1000.0 - 0.07 * x - 3.5e-3 * (x - 277.0) ** 2 for x in xs]

    coefficients = module._polyfit(xs, ys, 4)

    for x, y in zip(xs, ys, strict=True):
        assert module._horner(coefficients, x) == pytest.approx(y, rel=1e-10)


def test_liquid_polynomials_follow_the_property_source() -> None:
    reference = ReferenceWaterAir()

    polynomials = fit_liquid_polynomials(reference, 5.0, 45.0)

    assert max(polynomials.max_error.values()) < 1e-4
    for temperature in (7.3, 22.0, 41.9):
        fitted = polynomials.evaluate(temperature)
        exact = reference.liquid(temperature)
        assert fitted.density_kg_per_m3 == pytest.approx(
            exact.density_kg_per_m3, rel=1e-4
        )
        assert fitted.viscosity_pa_s == pytest.approx(exact.viscosity_pa_s, rel=1e-4)
    # Water expands about 0.03 % per kelvin at 30 C.
    assert polynomials.expansion_coefficient_per_k(30.0) == pytest.approx(
        3.0e-4, rel=0.05
    )


def test_fit_needs_a_usable_temperature_range() -> None:
    with pytest.raises(ValueError, match="at least 5 K"):
        fit_liquid_polynomials(ReferenceWaterAir(), 20.0, 22.0)


def test_missing_neqsim_is_reported_not_substituted(tumbler, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "neqsim", None)

    with pytest.raises(RuntimeError, match="ReferenceWaterAir"):
        VesselCoolingCase(geometry=tumbler, ambient=ROOM, liquid_temperature_c=40.0)


def test_neqsim_properties_agree_with_the_reference_correlations() -> None:
    pytest.importorskip("neqsim")
    neqsim_source = NeqSimWaterAir()
    reference = ReferenceWaterAir()

    for temperature in (5.0, 20.0, 40.0, 60.0):
        water, water_reference = (
            neqsim_source.liquid(temperature),
            reference.liquid(temperature),
        )
        air, air_reference = neqsim_source.air(temperature), reference.air(temperature)
        for name in (
            "density_kg_per_m3",
            "viscosity_pa_s",
            "thermal_conductivity_w_per_m_k",
            "heat_capacity_j_per_kg_k",
        ):
            assert getattr(water, name) == pytest.approx(
                getattr(water_reference, name), rel=0.015
            )
            assert getattr(air, name) == pytest.approx(
                getattr(air_reference, name), rel=0.02
            )
        assert neqsim_source.saturation_pressure_pa(temperature) == pytest.approx(
            reference.saturation_pressure_pa(temperature), rel=0.002
        )
        assert neqsim_source.latent_heat_j_per_kg(temperature) == pytest.approx(
            reference.latent_heat_j_per_kg(temperature), rel=0.002
        )
    assert "IF97" in neqsim_source.describe()["liquid"]


# ------------------------------------------------------------- air-side model


def test_surface_at_room_temperature_loses_heat_only_by_evaporation() -> None:
    flux = free_surface_flux(
        20.0,
        ambient=ROOM,
        properties=ReferenceWaterAir(),
        characteristic_length_m=0.017,
    )

    assert flux.convection_w_per_m2 == pytest.approx(0.0, abs=1e-9)
    assert flux.radiation_w_per_m2 == pytest.approx(0.0, abs=1e-9)
    assert flux.evaporation_w_per_m2 > 50.0
    assert flux.total_w_per_m2 == pytest.approx(flux.evaporation_w_per_m2)


def test_saturated_room_at_surface_temperature_exchanges_nothing() -> None:
    flux = free_surface_flux(
        20.0,
        ambient=Ambient(20.0, 1.0),
        properties=ReferenceWaterAir(),
        characteristic_length_m=0.017,
    )

    assert flux.total_w_per_m2 == pytest.approx(0.0, abs=1e-9)
    assert flux.evaporation_rate_kg_per_m2_s == pytest.approx(0.0, abs=1e-15)


def test_evaporation_dominates_a_warm_open_surface() -> None:
    flux = free_surface_flux(
        40.0,
        ambient=ROOM,
        properties=ReferenceWaterAir(),
        characteristic_length_m=0.0347 / 2,
    )

    assert flux.total_w_per_m2 == pytest.approx(1237.0, rel=0.01)
    assert flux.evaporation_w_per_m2 / flux.total_w_per_m2 == pytest.approx(
        0.76, abs=0.02
    )
    assert flux.radiation_w_per_m2 == pytest.approx(
        0.95 * 5.670374419e-8 * (313.15**4 - 293.15**4)
    )
    assert flux.evaporation_w_per_m2 == pytest.approx(
        flux.evaporation_rate_kg_per_m2_s * 2.501e6
        - flux.evaporation_rate_kg_per_m2_s * 2361.0 * 40.0
    )


def test_drier_air_and_no_evaporation_bracket_the_surface_flux() -> None:
    arguments = {
        "properties": ReferenceWaterAir(),
        "characteristic_length_m": 0.017,
    }
    humid = free_surface_flux(35.0, ambient=Ambient(20.0, 0.8), **arguments)
    dry = free_surface_flux(35.0, ambient=Ambient(20.0, 0.2), **arguments)
    sealed = free_surface_flux(
        35.0, ambient=Ambient(20.0, 0.2), evaporation=False, **arguments
    )

    assert dry.evaporation_w_per_m2 > humid.evaporation_w_per_m2 > 0.0
    assert sealed.evaporation_w_per_m2 == 0.0
    assert sealed.total_w_per_m2 < humid.total_w_per_m2


def test_cold_surface_gains_heat_and_condenses() -> None:
    flux = free_surface_flux(
        5.0,
        ambient=Ambient(25.0, 0.7),
        properties=ReferenceWaterAir(),
        characteristic_length_m=0.017,
    )

    assert flux.convection_w_per_m2 < 0.0
    assert flux.radiation_w_per_m2 < 0.0
    assert flux.evaporation_rate_kg_per_m2_s < 0.0


def test_near_boiling_surface_is_refused() -> None:
    with pytest.raises(ValueError, match="boiling"):
        free_surface_flux(
            97.0,
            ambient=ROOM,
            properties=ReferenceWaterAir(),
            characteristic_length_m=0.017,
        )


def test_vertical_wall_flux_separates_radiation() -> None:
    arguments = {
        "ambient": ROOM,
        "properties": ReferenceWaterAir(),
        "height_m": 0.079,
        "emissivity": 0.9,
    }
    both = vertical_wall_flux(40.0, **arguments)
    convection_only = vertical_wall_flux(40.0, radiation=False, **arguments)

    assert convection_only.radiation_w_per_m2 == 0.0
    assert both.total_w_per_m2 - convection_only.total_w_per_m2 == pytest.approx(
        both.radiation_w_per_m2
    )
    # Natural convection from a small vertical surface is a few W/m2K.
    assert 3.0 < both.convective_coefficient_w_per_m2_k < 8.0
    assert vertical_wall_flux(20.0, **arguments).total_w_per_m2 == pytest.approx(
        0.0, abs=1e-9
    )


def test_flux_table_interpolates_and_linearises(case) -> None:
    table = case.flux_tables["freeSurface"]

    assert isinstance(table, FluxTable)
    assert table.temperatures_c[0] == 5.0
    assert table.temperatures_c[-1] == 45.0
    midpoint = table.value(30.5)
    assert table.value(30.0) < midpoint < table.value(31.0)
    assert table.value(-50.0) == table.total_w_per_m2[0]
    assert table.value(500.0) == table.total_w_per_m2[-1]
    assert all(
        later > earlier
        for earlier, later in zip(
            table.total_w_per_m2, table.total_w_per_m2[1:], strict=False
        )
    )

    coefficient, reference, worst = table.linearised(18.0, 40.0)
    assert coefficient > 0.0
    assert worst < 0.15 * table.value(40.0)
    assert coefficient * (30.0 - reference) == pytest.approx(table.value(30.0), rel=0.2)

    # Evaporation holds the no-flux temperature below the room.
    equilibrium = table.equilibrium_temperature_c()
    assert 10.0 < equilibrium < ROOM.temperature_c


# ----------------------------------------------------------------------- mesh


def test_mesh_is_sized_from_the_geometry(tumbler) -> None:
    reference = VesselMesh.for_geometry(tumbler)
    coarse = VesselMesh.for_geometry(tumbler, radial_cells=45)

    assert reference.radial_cells == 64
    assert reference.liquid_cells == 64 * reference.depth_cells
    assert 0.4 < coarse.liquid_cells / reference.liquid_cells < 0.6
    assert coarse.wall_cells >= 3

    with pytest.raises(ValueError):
        VesselMesh.for_geometry(tumbler, radial_cells=4)
    with pytest.raises(ValueError):
        VesselMesh(radial_cells=2)


# ----------------------------------------------------------------------- case


def test_case_defaults_and_derived_quantities(case) -> None:
    assert case.wall_temperature_c == 40.0
    assert case.wall_material is SODA_LIME_GLASS
    assert case.table_range_c == (5, 45)
    assert case.liquid_mass_kg * 1e3 == pytest.approx(50.9, abs=0.1)
    assert case.wall_mass_kg * 1e3 == pytest.approx(148.8, abs=0.2)
    assert case.liquid_rayleigh == pytest.approx(2.9e6, rel=0.05)
    assert case.validity_warnings() == ()


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"flavour": "org"}, "legacy"),
        ({"flux_boundary": "table"}, "flux_boundary"),
        ({"liquid_temperature_c": 0.2}, "freezing"),
        ({"liquid_temperature_c": 96.0}, "boiling"),
        ({"end_time_s": 0.0}, "end_time_s"),
        ({"support_coefficient_w_per_m2_k": -1.0}, "support"),
        ({"wedge_angle_deg": 45.0}, "wedge"),
    ],
)
def test_invalid_case_inputs_are_rejected(tumbler, changes, message) -> None:
    arguments = {
        "geometry": tumbler,
        "ambient": ROOM,
        "liquid_temperature_c": 40.0,
        "properties": ReferenceWaterAir(),
    }
    arguments.update(changes)

    with pytest.raises(ValueError, match=message):
        VesselCoolingCase(**arguments)


def test_ambient_requires_a_physical_humidity() -> None:
    with pytest.raises(ValueError, match="relative_humidity"):
        Ambient(20.0, 40.0)


def test_large_hot_vessel_is_flagged() -> None:
    tank = VesselGeometry.cylinder(
        inner_radius_m=0.5,
        height_m=1.2,
        liquid_depth_m=1.0,
        wall_thickness_m=0.005,
        base_thickness_m=0.01,
    )
    case = VesselCoolingCase(
        geometry=tank,
        ambient=ROOM,
        liquid_temperature_c=80.0,
        wall_material=STAINLESS_STEEL_304,
        properties=ReferenceWaterAir(),
    )

    warnings = " ".join(case.validity_warnings())

    assert "turbulent" in warnings
    assert "70 C" in warnings


def test_well_mixed_estimate_conserves_energy_and_bounds_the_cooling(case) -> None:
    estimate = case.lumped_estimate()

    assert estimate.start_temperature_c == pytest.approx(40.0)
    assert estimate.times_s[-1] == pytest.approx(case.end_time_s)
    assert all(
        later < earlier
        for earlier, later in zip(
            estimate.temperatures_c, estimate.temperatures_c[1:], strict=False
        )
    )
    # Initial rate is the summed surface loss over the summed heat capacity.
    areas, tables = case.patch_areas_m2, case.flux_tables
    loss = sum(tables[name].value(40.0) * areas[name] for name in areas)
    assert estimate.initial_heat_loss_w == pytest.approx(loss)
    first_step = estimate.temperatures_c[0] - estimate.temperatures_c[1]
    assert first_step == pytest.approx(loss / estimate.heat_capacity_j_per_k, rel=0.01)

    times = [estimate.time_to_temperature(t) for t in (35.0, 30.0, 25.0)]
    assert times == sorted(times)
    assert 5.0 * 60 < times[1] < 12.0 * 60
    assert estimate.time_to_temperature(10.0) is None
    # Evaporation takes the vessel below room temperature.
    assert estimate.temperatures_c[-1] < ROOM.temperature_c


def test_cold_wall_lowers_the_well_mixed_start(tumbler) -> None:
    case = VesselCoolingCase(
        geometry=tumbler,
        ambient=ROOM,
        liquid_temperature_c=40.0,
        wall_temperature_c=20.0,
        properties=ReferenceWaterAir(),
    )

    start = case.lumped_estimate().start_temperature_c

    # 51 g of water against 149 g of glass: the glass takes about a third.
    assert start == pytest.approx(32.6, abs=0.3)


def test_written_case_is_complete_and_traceable(case, tmp_path) -> None:
    written = case.write(tmp_path / "case")

    for expected in (
        "0/liquid/T",
        "0/liquid/U",
        "0/liquid/p",
        "0/liquid/p_rgh",
        "0/wall/T",
        "0/wall/p",
        "constant/g",
        "constant/liquid/hRef",
        "constant/regionProperties",
        "constant/liquid/thermophysicalProperties",
        "constant/wall/thermophysicalProperties",
        "system/blockMeshDict",
        "system/controlDict",
        "system/liquid/fvSchemes",
        "system/liquid/fvSolution",
        "system/wall/fvSolution",
        "vessel_cooling_basis.json",
    ):
        assert expected in written

    root = tmp_path / "case"
    liquid = (root / "constant/liquid/thermophysicalProperties").read_text()
    assert "icoPolynomial" in liquid
    assert "hPolynomial" in liquid
    assert "rhoCoeffs<8>" in liquid

    temperature = (root / "0/liquid/T").read_text()
    assert "codedMixed" in temperature
    assert "flux_freeSurface" in temperature
    assert "const label n = 41;" in temperature
    assert "const scalar origin = 278.15;" in temperature
    assert "internalField   uniform 313.15;" in temperature
    assert "turbulentTemperatureRadCoupledMixed" in temperature

    wall = (root / "0/wall/T").read_text()
    for patch in ("outerWall", "innerWall", "base"):
        assert f"flux_{patch}" in wall

    solution = (root / "system/liquid/fvSolution").read_text()
    assert "PCG" in solution
    # The pressure level is pinned mid-liquid, with the hydrostatic reference
    # height at the same level so the pin does not drive a spurious jet.
    assert "pRefPoint       (0.012 0.009 0);" in solution
    assert "value           0.009;" in (root / "constant/liquid/hRef").read_text()

    mesh = (root / "system/blockMeshDict").read_text()
    assert mesh.count("hex (") == 5
    assert mesh.count("polyLine") == 8
    assert "wedge" in mesh

    control = (root / "system/controlDict").read_text()
    assert "application     chtMultiRegionFoam;" in control
    assert "endTime         3600;" in control
    assert "areaIntegrate" in control

    basis = json.loads((root / "vessel_cooling_basis.json").read_text())
    assert basis["inputs"]["ambient_relative_humidity"] == 0.40
    assert basis["property_models"]["source"].startswith("published correlations")
    assert basis["mesh"]["wedge_angle_deg"] == 5.0
    assert len(basis["flux_tables"]["temperature_c"]) == 41
    assert basis["assumptions"]
    assert basis["screening"]["free_surface_equilibrium_c"] < 20.0


def test_linearised_boundary_needs_no_compiler_and_says_what_it_costs(
    tumbler, tmp_path
) -> None:
    case = VesselCoolingCase(
        geometry=tumbler,
        ambient=ROOM,
        liquid_temperature_c=40.0,
        properties=ReferenceWaterAir(),
        flux_boundary="linearised",
    )

    case.write(tmp_path / "case")

    temperature = (tmp_path / "case/0/liquid/T").read_text()
    assert "externalWallHeatFluxTemperature" in temperature
    assert "codedMixed" not in temperature
    assert "codedMixed" not in (tmp_path / "case/0/wall/T").read_text()
    assert any("screening only" in text for text in case.validity_warnings())


def test_write_refuses_to_replace_a_case_unless_asked(case, tmp_path) -> None:
    case.write(tmp_path / "case")

    with pytest.raises(FileExistsError):
        case.write(tmp_path / "case")
    case.write(tmp_path / "case", overwrite=True)


def test_run_reports_missing_openfoam(case, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(module, "detect_openfoam", lambda **_: None)
    case.write(tmp_path / "case")

    outcome = case.run(tmp_path / "case")

    assert outcome.status == "not_executed"
    assert "chtMultiRegionFoam" in outcome.message
    assert "splitMeshRegions -cellZones -overwrite" in outcome.message


def test_commands_write_logs_and_failures_are_explained(tmp_path) -> None:
    python = shlex.quote(Path(sys.executable).as_posix())

    passed = module._run_logged(
        f"{python} -c \"print('meshed')\"", tmp_path, "path", 60
    )
    failed = module._run_logged(
        f"{python} -c \"raise SystemExit('administrator rights')\"",
        tmp_path,
        "path",
        60,
    )

    assert passed.succeeded
    assert "meshed" in passed.stdout_tail
    assert len(list(tmp_path.glob("log.*"))) == 2
    assert not failed.succeeded
    assert "normal user" in module._explain_failure(failed.command, failed, tmp_path)

    compiler = RunStep("chtMultiRegionFoam", 1, "Failed wmake libso", "")
    assert "linearised" in module._explain_failure(compiler.command, compiler, tmp_path)
    other = RunStep("blockMesh", 1, "FOAM FATAL ERROR", "")
    assert "log.blockMesh" in module._explain_failure(other.command, other, tmp_path)


# -------------------------------------------------------------------- results


def _write_monitor(root: Path, region: str, name: str, start: str, rows) -> None:
    folder = root / "postProcessing" / region / name / start
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["# Time    value"]
    lines += ["\t".join(f"{value:.12e}" for value in row) for row in rows]
    (folder / "data.dat").write_text("\n".join(lines) + "\n")


def test_results_are_read_back_for_the_whole_vessel(case, tmp_path) -> None:
    root = tmp_path / "case"
    case.write(root)
    times = [0.0, 100.0, 200.0, 300.0, 400.0]
    liquid = [313.15, 311.15, 309.15, 307.15, 305.15]
    _write_monitor(root, "liquid", "liquidMeanT", "0", zip(times[:3], liquid[:3]))
    # A restart continues in a new start-time folder and repeats one row.
    _write_monitor(root, "liquid", "liquidMeanT", "200", zip(times[2:], liquid[2:]))
    _write_monitor(
        root,
        "liquid",
        "surfaceT",
        "0",
        [(t, value - 1.0) for t, value in zip(times, liquid)],
    )
    _write_monitor(
        root,
        "wall",
        "wallMeanT",
        "0",
        [(t, value - 0.5) for t, value in zip(times, liquid)],
    )
    _write_monitor(
        root,
        "liquid",
        "liquidMinMax",
        "0",
        [(t, value - 2.0, value + 0.2, 0.0, 0.012) for t, value in zip(times, liquid)],
    )
    # One 5 degree wedge of the vessel loses 0.05 W through the free surface.
    _write_monitor(root, "liquid", "heatFreeSurface", "0", [(t, -0.05) for t in times])
    _write_monitor(root, "wall", "heatOuterWall", "0", [(t, -0.02) for t in times])

    results = read_vessel_cooling_results(root)

    assert results.times_s == tuple(times)
    assert results.liquid_mean_c == pytest.approx([40.0, 38.0, 36.0, 34.0, 32.0])
    assert results.end_time_s == 400.0
    assert results.time_to_liquid_temperature(35.0) == pytest.approx(250.0)
    assert results.time_to_liquid_temperature(20.0) is None
    assert results.at(150.0)["liquid_mean_c"] == pytest.approx(37.0)
    assert results.at(150.0)["surface_mean_c"] == pytest.approx(36.0)
    assert results.liquid_min_c[0] == pytest.approx(38.0)
    assert max(results.max_velocity_m_per_s) == pytest.approx(0.012)

    assert results.heat_rate_w["freeSurface"][0] == pytest.approx(0.05 * 72)
    assert results.heat_lost_j["freeSurface"] == pytest.approx(0.05 * 72 * 400.0)
    assert results.heat_lost_j["outerWall"] == pytest.approx(0.02 * 72 * 400.0)
    assert results.total_heat_lost_j == pytest.approx(0.07 * 72 * 400.0)

    split = results.free_surface_split_j
    assert set(split) == {"convection", "radiation", "evaporation"}
    assert split["evaporation"] > split["convection"] > 0.0
    assert results.evaporated_mass_kg > 0.0
    assert results.warnings == ()


def test_reading_an_unsolved_case_fails_clearly(case, tmp_path) -> None:
    case.write(tmp_path / "case")

    with pytest.raises(FileNotFoundError, match="run the case first"):
        read_vessel_cooling_results(tmp_path / "case")
