"""Cool or heat a liquid in an open vessel: NeqSim properties to a conjugate case.

A glass of water left on a table, a beaker on a bench, an open sample pot: the
liquid circulates by natural convection, the wall conducts, and the surfaces lose
heat to the room by convection, radiation and - usually the largest term -
evaporation. None of that is a pipe-flow problem, so the steady RANS and volume
of fluid cases in :mod:`cfd_coupling.openfoam` do not apply.

This module builds the case that does:

* The liquid and the vessel wall are meshed together as an axisymmetric wedge and
  solved as conjugate heat transfer (``chtMultiRegionFoam``), laminar, with the
  liquid density, viscosity, conductivity and heat capacity as polynomials in
  temperature fitted to NeqSim values.
* The air is not meshed. It enters as a heat flux that depends on the local
  surface temperature, tabulated per kelvin from NeqSim air and water properties
  and standard natural-convection correlations, with evaporation by the heat and
  mass transfer analogy.
* A well-mixed estimate using the same flux tables gives the fastest cooling the
  air side allows, which bounds the CFD result and is available when OpenFOAM is
  not.

NeqSim supplies every fluid property. A set of published correlations is included
for use where NeqSim is not installed; it is never substituted silently.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from itertools import pairwise
from math import ceil, cos, exp, floor, hypot, isfinite, log, pi, radians, sin
from pathlib import Path
from typing import Any, Protocol

from ._vessel_templates import (
    _CODED_FLUX,
    _CONTROL_DICT,
    _HEAT_FLUX_FIELD,
    _LIQUID_SCHEMES,
    _LIQUID_SOLUTION,
    _LIQUID_THERMO,
    _MIN_MAX,
    _MONITOR,
    _PATCH_VALUE,
    _VOLUME_MEAN,
    _WALL_SCHEMES,
    _WALL_SOLUTION,
    _WALL_THERMO,
)
from .multiphase import GRAVITY_M_PER_S2
from .openfoam import RunOutcome, RunStep, _foam_file, _tail, detect_openfoam

STANDARD_ATMOSPHERE_PA = 101325.0

_KELVIN = 273.15
_STEFAN_BOLTZMANN = 5.670374419e-8
_GAS_CONSTANT = 8.314462618
_WATER_MOLAR_MASS = 0.018015
_DRY_AIR_GAS_CONSTANT = 287.05

# Binary diffusivity of water vapour in air at 273.15 K and one atmosphere, and its
# temperature exponent (Marrero and Mason, 1972).
_VAPOUR_DIFFUSIVITY_M2_PER_S = 2.26e-5
_VAPOUR_DIFFUSIVITY_EXPONENT = 1.81

# Above this Rayleigh number natural convection in the liquid is no longer laminar.
_LAMINAR_RAYLEIGH_LIMIT = 1.0e9

# The low-rate heat and mass transfer analogy degrades as the vapour fraction at the
# surface grows; the film-theory correction applied here holds to roughly this.
_MAX_VAPOUR_FRACTION = 0.8

_BASIS_FILE = "vessel_cooling_basis.json"

_LIQUID = "liquid"
_WALL = "wall"
_PATCH_SURFACE = "freeSurface"
_PATCH_INNER = "innerWall"
_PATCH_OUTER = "outerWall"
_PATCH_BASE = "base"

_POLYNOMIAL_DEGREE = {
    "density": 4,
    "viscosity": 6,
    "thermal_conductivity": 3,
    "heat_capacity": 4,
}


def _require_positive(name: str, value: float | None) -> None:
    if value is None or not isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a positive finite number")


# ------------------------------------------------------------------- geometry


@dataclass(frozen=True)
class VesselGeometry:
    """An open, flat-bottomed, axisymmetric vessel and the liquid level in it.

    ``profile`` is the inner wall as ``(height above the inner bottom, inner
    radius)`` pairs in metres, starting at height zero and ending at the rim.
    Straight segments join the points, so a curved wall needs enough of them.
    """

    profile: tuple[tuple[float, float], ...]
    liquid_depth_m: float
    wall_thickness_m: float
    base_thickness_m: float

    def __post_init__(self) -> None:
        points = tuple((float(z), float(r)) for z, r in self.profile)
        object.__setattr__(self, "profile", points)
        if len(points) < 2:
            raise ValueError("profile needs at least a bottom and a rim point")
        if abs(points[0][0]) > 1e-12:
            raise ValueError("profile must start at height zero, the inner bottom")
        for (z0, _), (z1, _) in pairwise(points):
            if not z1 > z0:
                raise ValueError("profile heights must increase strictly")
        for z, r in points:
            if not (isfinite(z) and isfinite(r)) or r <= 0.0:
                raise ValueError("profile radii must be positive finite numbers")
        _require_positive("wall_thickness_m", self.wall_thickness_m)
        _require_positive("base_thickness_m", self.base_thickness_m)
        _require_positive("liquid_depth_m", self.liquid_depth_m)
        if self.liquid_depth_m >= self.height_m:
            raise ValueError(
                "liquid_depth_m must be below the rim height; a brim-full vessel has "
                "no dry wall and is not covered by this mesh"
            )

    @classmethod
    def cylinder(
        cls,
        *,
        inner_radius_m: float,
        height_m: float,
        liquid_depth_m: float,
        wall_thickness_m: float,
        base_thickness_m: float,
    ) -> VesselGeometry:
        """A straight-sided beaker, mug or pot."""
        _require_positive("inner_radius_m", inner_radius_m)
        _require_positive("height_m", height_m)
        return cls(
            profile=((0.0, inner_radius_m), (height_m, inner_radius_m)),
            liquid_depth_m=liquid_depth_m,
            wall_thickness_m=wall_thickness_m,
            base_thickness_m=base_thickness_m,
        )

    @classmethod
    def tumbler(
        cls,
        *,
        bottom_radius_m: float,
        widest_radius_m: float,
        widest_height_m: float,
        rim_radius_m: float,
        height_m: float,
        liquid_depth_m: float,
        wall_thickness_m: float,
        base_thickness_m: float,
        points_per_arc: int = 24,
    ) -> VesselGeometry:
        """A rounded glass: the wall bulges to a widest point, then closes to the rim.

        Both arcs are parabolas with a vertical tangent at the widest point, which
        is how a tumbler measured off a photograph is usually described.
        """
        for name, value in (
            ("bottom_radius_m", bottom_radius_m),
            ("widest_radius_m", widest_radius_m),
            ("widest_height_m", widest_height_m),
            ("rim_radius_m", rim_radius_m),
            ("height_m", height_m),
        ):
            _require_positive(name, value)
        if not widest_height_m < height_m:
            raise ValueError("widest_height_m must be below the rim height")
        if widest_radius_m < max(bottom_radius_m, rim_radius_m):
            raise ValueError("widest_radius_m must not be less than the other radii")
        if points_per_arc < 2:
            raise ValueError("points_per_arc must be at least 2")

        profile: list[tuple[float, float]] = []
        for i in range(points_per_arc + 1):
            z = widest_height_m * i / points_per_arc
            shape = ((widest_height_m - z) / widest_height_m) ** 2
            profile.append(
                (z, widest_radius_m - (widest_radius_m - bottom_radius_m) * shape)
            )
        upper = height_m - widest_height_m
        for i in range(1, points_per_arc + 1):
            z = widest_height_m + upper * i / points_per_arc
            shape = ((z - widest_height_m) / upper) ** 2
            profile.append(
                (z, widest_radius_m - (widest_radius_m - rim_radius_m) * shape)
            )
        return cls(
            profile=tuple(profile),
            liquid_depth_m=liquid_depth_m,
            wall_thickness_m=wall_thickness_m,
            base_thickness_m=base_thickness_m,
        )

    @property
    def height_m(self) -> float:
        """Rim height above the inner bottom."""
        return self.profile[-1][0]

    @property
    def bottom_radius_m(self) -> float:
        return self.profile[0][1]

    def inner_radius(self, height_m: float) -> float:
        """Inner radius at a height above the inner bottom."""
        heights = [z for z, _ in self.profile]
        if height_m <= heights[0]:
            return self.profile[0][1]
        if height_m >= heights[-1]:
            return self.profile[-1][1]
        upper = bisect_right(heights, height_m)
        (z0, r0), (z1, r1) = self.profile[upper - 1], self.profile[upper]
        return r0 + (r1 - r0) * (height_m - z0) / (z1 - z0)

    def profile_between(
        self, lower_m: float, upper_m: float
    ) -> list[tuple[float, float]]:
        """The inner wall between two heights, end points included."""
        inside = [(z, r) for z, r in self.profile if lower_m < z < upper_m]
        return [
            (lower_m, self.inner_radius(lower_m)),
            *inside,
            (upper_m, self.inner_radius(upper_m)),
        ]

    @property
    def free_surface_radius_m(self) -> float:
        return self.inner_radius(self.liquid_depth_m)

    @property
    def free_surface_area_m2(self) -> float:
        return pi * self.free_surface_radius_m**2

    @property
    def liquid_volume_m3(self) -> float:
        return _revolved_volume(self.profile_between(0.0, self.liquid_depth_m))

    @property
    def wall_volume_m3(self) -> float:
        """Solid volume of the side wall and the base."""
        inner = self.profile_between(0.0, self.height_m)
        outer = [(z, r + self.wall_thickness_m) for z, r in inner]
        side = _revolved_volume(outer) - _revolved_volume(inner)
        return side + pi * self._outer_bottom_radius**2 * self.base_thickness_m

    @property
    def dry_inner_wall_area_m2(self) -> float:
        """Inner wall above the liquid, which faces the air inside the vessel."""
        return _revolved_area(self.profile_between(self.liquid_depth_m, self.height_m))

    @property
    def outer_wall_area_m2(self) -> float:
        """Outside of the side wall and base edge, plus the top of the rim."""
        inner = self.profile_between(0.0, self.height_m)
        side = _revolved_area([(z, r + self.wall_thickness_m) for z, r in inner])
        edge = 2.0 * pi * self._outer_bottom_radius * self.base_thickness_m
        rim_inner = self.profile[-1][1]
        rim = pi * ((rim_inner + self.wall_thickness_m) ** 2 - rim_inner**2)
        return side + edge + rim

    @property
    def base_area_m2(self) -> float:
        """Underside of the vessel, in contact with whatever it stands on."""
        return pi * self._outer_bottom_radius**2

    @property
    def outer_height_m(self) -> float:
        return self.height_m + self.base_thickness_m

    @property
    def _outer_bottom_radius(self) -> float:
        return self.bottom_radius_m + self.wall_thickness_m


def _revolved_volume(points: Sequence[tuple[float, float]]) -> float:
    return sum(
        pi * (z1 - z0) * (r0 * r0 + r0 * r1 + r1 * r1) / 3.0
        for (z0, r0), (z1, r1) in pairwise(points)
    )


def _revolved_area(points: Sequence[tuple[float, float]]) -> float:
    return sum(
        pi * (r0 + r1) * hypot(z1 - z0, r1 - r0)
        for (z0, r0), (z1, r1) in pairwise(points)
    )


# ----------------------------------------------------------------- properties


@dataclass(frozen=True)
class ThermalProperties:
    """The four properties a buoyant heat-transfer case needs, at one temperature."""

    density_kg_per_m3: float
    viscosity_pa_s: float
    thermal_conductivity_w_per_m_k: float
    heat_capacity_j_per_kg_k: float

    @property
    def kinematic_viscosity_m2_per_s(self) -> float:
        return self.viscosity_pa_s / self.density_kg_per_m3

    @property
    def thermal_diffusivity_m2_per_s(self) -> float:
        return self.thermal_conductivity_w_per_m_k / (
            self.density_kg_per_m3 * self.heat_capacity_j_per_kg_k
        )

    @property
    def prandtl(self) -> float:
        return self.kinematic_viscosity_m2_per_s / self.thermal_diffusivity_m2_per_s


class PropertySource(Protocol):
    """Where liquid water, air and the water saturation line come from."""

    name: str

    def liquid(self, temperature_c: float) -> ThermalProperties: ...

    def air(self, temperature_c: float) -> ThermalProperties: ...

    def saturation_pressure_pa(self, temperature_c: float) -> float: ...

    def latent_heat_j_per_kg(self, temperature_c: float) -> float: ...

    def describe(self) -> dict[str, str]: ...


class NeqSimWaterAir:
    """Water from IAPWS-IF97 and dry air from SRK, both evaluated by NeqSim.

    NeqSim's ``SystemWaterIF97`` is used for the liquid because the CPA equation
    of state gives a liquid-water heat capacity 10 to 14 % low, which would move
    every cooling time by the same amount.

    Air thermal conductivity is taken from NeqSim's Chung method. The default
    method is nearly flat with temperature for air (about 4 % low at 40 C and
    14 % low at 90 C), which would under-predict convection from a hot surface.
    """

    name = "NeqSim"

    def __init__(self, pressure_pa: float = STANDARD_ATMOSPHERE_PA) -> None:
        _require_positive("pressure_pa", pressure_pa)
        try:
            from neqsim import jneqsim  # type: ignore
        except Exception as error:  # ImportError, or a JVM that will not start
            raise RuntimeError(
                "NeqSim is not available, so water and air properties cannot be "
                "evaluated. Install the 'neqsim' package, or pass "
                "properties=ReferenceWaterAir() to use published correlations "
                "instead and record that substitution."
            ) from error
        self._jneqsim = jneqsim
        self._steam = jneqsim.thermo.util.steam.Iapws_if97
        self.pressure_pa = float(pressure_pa)
        self._air_cache: dict[float, ThermalProperties] = {}
        self._liquid_cache: dict[float, ThermalProperties] = {}

    def liquid(self, temperature_c: float) -> ThermalProperties:
        key = round(temperature_c, 6)
        if key not in self._liquid_cache:
            system = self._jneqsim.thermo.system.SystemWaterIF97(
                temperature_c + _KELVIN, self.pressure_pa / 1e5
            )
            system.addComponent("water", 1.0)
            self._liquid_cache[key] = self._flash(system)
        return self._liquid_cache[key]

    def air(self, temperature_c: float) -> ThermalProperties:
        key = round(temperature_c, 6)
        if key not in self._air_cache:
            system = self._jneqsim.thermo.system.SystemSrkEos(
                temperature_c + _KELVIN, self.pressure_pa / 1e5
            )
            system.addComponent("nitrogen", 0.79)
            system.addComponent("oxygen", 0.21)
            system.setMixingRule("classic")
            self._air_cache[key] = self._flash(system, conductivity_model="Chung")
        return self._air_cache[key]

    def saturation_pressure_pa(self, temperature_c: float) -> float:
        return float(self._steam.psat_t(temperature_c + _KELVIN)) * 1e6

    def latent_heat_j_per_kg(self, temperature_c: float) -> float:
        temperature_k = temperature_c + _KELVIN
        saturation_mpa = float(self._steam.psat_t(temperature_k))
        vapour = float(self._steam.h_pt(saturation_mpa * 0.999, temperature_k))
        liquid = float(self._steam.h_pt(saturation_mpa * 1.001, temperature_k))
        return (vapour - liquid) * 1e3

    def describe(self) -> dict[str, str]:
        try:
            release = version("neqsim")
        except PackageNotFoundError:
            release = "unknown"
        return {
            "source": f"NeqSim {release}",
            "liquid": "neqsim.thermo.system.SystemWaterIF97 (IAPWS-IF97)",
            "air": "neqsim.thermo.system.SystemSrkEos, 79/21 N2/O2, classic mixing "
            "rule, Chung thermal conductivity",
            "saturation_line": "neqsim.thermo.util.steam.Iapws_if97 (psat_t, h_pt)",
        }

    def _flash(
        self, system: Any, *, conductivity_model: str | None = None
    ) -> ThermalProperties:
        operations = self._jneqsim.thermodynamicoperations.ThermodynamicOperations(
            system
        )
        operations.TPflash()
        system.initProperties()
        phase = system.getPhase(0)
        if conductivity_model:
            phase.getPhysicalProperties().setConductivityModel(conductivity_model)
            system.initPhysicalProperties()
        return ThermalProperties(
            density_kg_per_m3=float(phase.getDensity("kg/m3")),
            viscosity_pa_s=float(phase.getViscosity("kg/msec")),
            thermal_conductivity_w_per_m_k=float(phase.getThermalConductivity("W/mK")),
            heat_capacity_j_per_kg_k=float(phase.getCp("J/kgK")),
        )


class ReferenceWaterAir:
    """Published correlations for water and air near atmospheric pressure.

    For use where NeqSim is not installed. They agree with NeqSim to about one
    percent between 0 and 90 degrees Celsius, but a study that reports NeqSim
    properties must be run with :class:`NeqSimWaterAir`.
    """

    name = "reference correlations"

    def __init__(self, pressure_pa: float = STANDARD_ATMOSPHERE_PA) -> None:
        _require_positive("pressure_pa", pressure_pa)
        self.pressure_pa = float(pressure_pa)

    def liquid(self, temperature_c: float) -> ThermalProperties:
        t = temperature_c
        kelvin = t + _KELVIN
        density = (
            999.83952
            + 16.945176 * t
            - 7.9870401e-3 * t**2
            - 46.170461e-6 * t**3
            + 105.56302e-9 * t**4
            - 280.54253e-12 * t**5
        ) / (1.0 + 16.879850e-3 * t)
        return ThermalProperties(
            density_kg_per_m3=density,
            viscosity_pa_s=2.414e-5 * 10.0 ** (247.8 / (kelvin - 140.0)),
            thermal_conductivity_w_per_m_k=-0.5752
            + 6.397e-3 * kelvin
            - 8.151e-6 * kelvin**2,
            heat_capacity_j_per_kg_k=4217.4
            - 3.720283 * t
            + 0.1412855 * t**2
            - 2.654387e-3 * t**3
            + 2.093236e-5 * t**4,
        )

    def air(self, temperature_c: float) -> ThermalProperties:
        kelvin = temperature_c + _KELVIN
        ratio = (kelvin / _KELVIN) ** 1.5
        return ThermalProperties(
            density_kg_per_m3=self.pressure_pa / (_DRY_AIR_GAS_CONSTANT * kelvin),
            viscosity_pa_s=1.716e-5 * ratio * (_KELVIN + 110.4) / (kelvin + 110.4),
            thermal_conductivity_w_per_m_k=0.02414
            * ratio
            * (_KELVIN + 194.0)
            / (kelvin + 194.0),
            heat_capacity_j_per_kg_k=1006.0,
        )

    def saturation_pressure_pa(self, temperature_c: float) -> float:
        t = temperature_c
        return 611.21 * exp((18.678 - t / 234.5) * t / (257.14 + t))

    def latent_heat_j_per_kg(self, temperature_c: float) -> float:
        return 2.501e6 - 2361.0 * temperature_c

    def describe(self) -> dict[str, str]:
        return {
            "source": "published correlations, not NeqSim",
            "liquid": "Kell (1975) density; Vogel viscosity; polynomial conductivity "
            "and heat capacity",
            "air": "ideal gas with Sutherland viscosity and conductivity",
            "saturation_line": "Buck (1981) vapour pressure; linear latent heat",
        }


@dataclass(frozen=True)
class LiquidPolynomials:
    """Liquid properties as polynomials in absolute temperature, as OpenFOAM reads them.

    Coefficients are in ascending powers of temperature in kelvin. ``max_error``
    is the largest relative departure of each fit from the tabulated values.
    """

    temperature_range_c: tuple[float, float]
    density: tuple[float, ...]
    viscosity: tuple[float, ...]
    thermal_conductivity: tuple[float, ...]
    heat_capacity: tuple[float, ...]
    max_error: dict[str, float]

    def evaluate(self, temperature_c: float) -> ThermalProperties:
        kelvin = temperature_c + _KELVIN
        return ThermalProperties(
            density_kg_per_m3=_horner(self.density, kelvin),
            viscosity_pa_s=_horner(self.viscosity, kelvin),
            thermal_conductivity_w_per_m_k=_horner(self.thermal_conductivity, kelvin),
            heat_capacity_j_per_kg_k=_horner(self.heat_capacity, kelvin),
        )

    def expansion_coefficient_per_k(self, temperature_c: float) -> float:
        """Volumetric thermal expansion, from the density polynomial."""
        kelvin = temperature_c + _KELVIN
        slope = sum(
            power * coefficient * kelvin ** (power - 1)
            for power, coefficient in enumerate(self.density)
            if power
        )
        return -slope / _horner(self.density, kelvin)


def fit_liquid_polynomials(
    properties: PropertySource, lower_c: float, upper_c: float
) -> LiquidPolynomials:
    """Tabulate the liquid every kelvin and fit the polynomials OpenFOAM needs."""
    if not upper_c - lower_c >= 5.0:
        raise ValueError("the fitted temperature range must span at least 5 K")
    count = max(12, ceil(upper_c - lower_c) + 1)
    temperatures = [
        lower_c + (upper_c - lower_c) * i / (count - 1) for i in range(count)
    ]
    rows = [properties.liquid(t) for t in temperatures]
    kelvin = [t + _KELVIN for t in temperatures]
    columns = {
        "density": [row.density_kg_per_m3 for row in rows],
        "viscosity": [row.viscosity_pa_s for row in rows],
        "thermal_conductivity": [row.thermal_conductivity_w_per_m_k for row in rows],
        "heat_capacity": [row.heat_capacity_j_per_kg_k for row in rows],
    }
    fits: dict[str, tuple[float, ...]] = {}
    errors: dict[str, float] = {}
    for name, values in columns.items():
        if any(not isfinite(value) or value <= 0.0 for value in values):
            raise ValueError(f"the property source returned a non-physical {name}")
        coefficients = _polyfit(kelvin, values, _POLYNOMIAL_DEGREE[name])
        fits[name] = coefficients
        errors[name] = max(
            abs(_horner(coefficients, x) / y - 1.0)
            for x, y in zip(kelvin, values, strict=True)
        )
    return LiquidPolynomials(
        temperature_range_c=(lower_c, upper_c), max_error=errors, **fits
    )


def _horner(coefficients: Sequence[float], x: float) -> float:
    total = 0.0
    for coefficient in reversed(coefficients):
        total = total * x + coefficient
    return total


def _polyfit(
    xs: Sequence[float], ys: Sequence[float], degree: int
) -> tuple[float, ...]:
    """Least-squares polynomial, ascending powers of ``x``.

    The fit is done in a variable scaled to [-1, 1], where the normal equations
    are well conditioned, and then expanded back to powers of ``x``.
    """
    centre = 0.5 * (max(xs) + min(xs))
    half = 0.5 * (max(xs) - min(xs))
    scaled = [(x - centre) / half for x in xs]
    size = degree + 1
    matrix = [
        [sum(s ** (i + j) for s in scaled) for j in range(size)] for i in range(size)
    ]
    rhs = [sum(y * s**i for s, y in zip(scaled, ys, strict=True)) for i in range(size)]
    local = _solve(matrix, rhs)

    # Expand sum a_k ((x - centre) / half)^k into powers of x.
    result = [0.0] * size
    binomial = [1.0]
    for k, a_k in enumerate(local):
        scale = a_k / half**k
        for j, weight in enumerate(binomial):
            result[j] += scale * weight * (-centre) ** (k - j)
        binomial = [
            (binomial[j - 1] if j else 0.0)
            + (binomial[j] if j < len(binomial) else 0.0)
            for j in range(len(binomial) + 1)
        ]
    return tuple(result)


def _solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    size = len(rhs)
    rows = [row[:] + [value] for row, value in zip(matrix, rhs, strict=True)]
    for column in range(size):
        pivot = max(range(column, size), key=lambda r: abs(rows[r][column]))
        if abs(rows[pivot][column]) < 1e-300:
            raise ValueError("polynomial fit is singular; widen the temperature range")
        rows[column], rows[pivot] = rows[pivot], rows[column]
        for r in range(column + 1, size):
            factor = rows[r][column] / rows[column][column]
            for c in range(column, size + 1):
                rows[r][c] -= factor * rows[column][c]
    solution = [0.0] * size
    for r in range(size - 1, -1, -1):
        known = sum(rows[r][c] * solution[c] for c in range(r + 1, size))
        solution[r] = (rows[r][size] - known) / rows[r][r]
    return solution


# ------------------------------------------------------------- air-side model


@dataclass(frozen=True)
class Ambient:
    """The room the vessel stands in.

    Relative humidity has no default on purpose: evaporation is usually the
    largest heat loss from an open warm liquid, so the value has to be measured
    or recorded as an assumption rather than inherited.
    """

    temperature_c: float
    relative_humidity: float
    pressure_pa: float = STANDARD_ATMOSPHERE_PA

    def __post_init__(self) -> None:
        if not isfinite(self.temperature_c):
            raise ValueError("ambient temperature_c must be finite")
        if not 0.0 <= self.relative_humidity <= 1.0:
            raise ValueError("relative_humidity is a fraction between 0 and 1")
        _require_positive("pressure_pa", self.pressure_pa)


@dataclass(frozen=True)
class SolidMaterial:
    """A vessel wall material with constant properties."""

    name: str
    density_kg_per_m3: float
    heat_capacity_j_per_kg_k: float
    thermal_conductivity_w_per_m_k: float
    emissivity: float

    def __post_init__(self) -> None:
        _require_positive("density_kg_per_m3", self.density_kg_per_m3)
        _require_positive("heat_capacity_j_per_kg_k", self.heat_capacity_j_per_kg_k)
        _require_positive(
            "thermal_conductivity_w_per_m_k", self.thermal_conductivity_w_per_m_k
        )
        if not 0.0 <= self.emissivity <= 1.0:
            raise ValueError("emissivity must be between 0 and 1")


# Typical handbook values; replace with datasheet values where they are known.
SODA_LIME_GLASS = SolidMaterial("soda-lime glass", 2500.0, 840.0, 1.0, 0.90)
BOROSILICATE_GLASS = SolidMaterial("borosilicate glass", 2230.0, 830.0, 1.14, 0.90)
PORCELAIN = SolidMaterial("glazed porcelain", 2400.0, 1070.0, 1.5, 0.92)
STAINLESS_STEEL_304 = SolidMaterial("stainless steel 304", 7900.0, 500.0, 15.0, 0.30)


@dataclass(frozen=True)
class SurfaceFlux:
    """Heat leaving a surface at one temperature, split by mechanism (W/m2)."""

    total_w_per_m2: float
    convection_w_per_m2: float
    radiation_w_per_m2: float
    evaporation_w_per_m2: float
    evaporation_rate_kg_per_m2_s: float
    convective_coefficient_w_per_m2_k: float
    rayleigh: float


def free_surface_flux(
    surface_temperature_c: float,
    *,
    ambient: Ambient,
    properties: PropertySource,
    characteristic_length_m: float,
    emissivity: float = 0.95,
    evaporation: bool = True,
) -> SurfaceFlux:
    """Heat leaving a horizontal liquid surface that faces up into still air.

    Convection is natural convection from a horizontal plate, with the buoyancy
    taken from the moist-air density difference so that light water vapour adds
    to the thermal driving force. Evaporation follows from the heat and mass
    transfer analogy with a film-theory correction for the vapour's own outward
    flow. ``characteristic_length_m`` is surface area over perimeter.
    """
    _require_positive("characteristic_length_m", characteristic_length_m)
    surface_k = surface_temperature_c + _KELVIN
    ambient_k = ambient.temperature_c + _KELVIN
    pressure = ambient.pressure_pa
    film = properties.air(0.5 * (surface_temperature_c + ambient.temperature_c))
    nu = film.kinematic_viscosity_m2_per_s
    alpha = film.thermal_diffusivity_m2_per_s

    vapour_ambient = ambient.relative_humidity * properties.saturation_pressure_pa(
        ambient.temperature_c
    )
    vapour_surface = (
        properties.saturation_pressure_pa(surface_temperature_c)
        if evaporation
        else vapour_ambient
    )
    if vapour_surface >= _MAX_VAPOUR_FRACTION * pressure:
        raise ValueError(
            f"at {surface_temperature_c:.1f} C the surface vapour pressure is "
            f"{vapour_surface / pressure:.0%} of ambient pressure; boiling and "
            "near-boiling evaporation are outside this model"
        )

    density_surface = _moist_air_density(surface_k, vapour_surface, pressure)
    density_ambient = _moist_air_density(ambient_k, vapour_ambient, pressure)
    difference = density_ambient - density_surface
    rayleigh = (
        GRAVITY_M_PER_S2
        * abs(difference)
        / (0.5 * (density_surface + density_ambient))
        * characteristic_length_m**3
        / (nu * alpha)
    )
    if difference > 0.0:
        # Light air at the surface rises: the unstable, strongly convecting case.
        nusselt = (
            0.54 * rayleigh**0.25 if rayleigh < 1.0e7 else 0.15 * rayleigh ** (1 / 3)
        )
    else:
        nusselt = 0.27 * rayleigh**0.25
    nusselt = max(nusselt, 1.0)  # never below pure conduction over the length scale
    coefficient = (
        nusselt * film.thermal_conductivity_w_per_m_k / characteristic_length_m
    )

    convection = coefficient * (surface_k - ambient_k)
    radiation = emissivity * _STEFAN_BOLTZMANN * (surface_k**4 - ambient_k**4)

    rate = 0.0
    latent = 0.0
    if evaporation:
        film_k = 0.5 * (surface_k + ambient_k)
        diffusivity = (
            _VAPOUR_DIFFUSIVITY_M2_PER_S
            * (film_k / _KELVIN) ** _VAPOUR_DIFFUSIVITY_EXPONENT
            * (STANDARD_ATMOSPHERE_PA / pressure)
        )
        lewis = alpha / diffusivity
        mass_coefficient = coefficient / (
            film.density_kg_per_m3 * film.heat_capacity_j_per_kg_k * lewis ** (2 / 3)
        )
        air_surface = pressure - vapour_surface
        air_ambient = pressure - vapour_ambient
        if abs(air_ambient - air_surface) > 1e-9 * pressure:
            log_mean_air = (air_ambient - air_surface) / log(air_ambient / air_surface)
        else:
            log_mean_air = air_ambient
        vapour_density_surface = (
            vapour_surface * _WATER_MOLAR_MASS / (_GAS_CONSTANT * surface_k)
        )
        vapour_density_ambient = (
            vapour_ambient * _WATER_MOLAR_MASS / (_GAS_CONSTANT * ambient_k)
        )
        rate = (
            mass_coefficient
            * (vapour_density_surface - vapour_density_ambient)
            * pressure
            / log_mean_air
        )
        latent = rate * properties.latent_heat_j_per_kg(surface_temperature_c)

    return SurfaceFlux(
        total_w_per_m2=convection + radiation + latent,
        convection_w_per_m2=convection,
        radiation_w_per_m2=radiation,
        evaporation_w_per_m2=latent,
        evaporation_rate_kg_per_m2_s=rate,
        convective_coefficient_w_per_m2_k=coefficient,
        rayleigh=rayleigh,
    )


def vertical_wall_flux(
    surface_temperature_c: float,
    *,
    ambient: Ambient,
    properties: PropertySource,
    height_m: float,
    emissivity: float,
    radiation: bool = True,
) -> SurfaceFlux:
    """Heat leaving a vertical wall in still air: Churchill and Chu, plus grey radiation."""
    _require_positive("height_m", height_m)
    surface_k = surface_temperature_c + _KELVIN
    ambient_k = ambient.temperature_c + _KELVIN
    film = properties.air(0.5 * (surface_temperature_c + ambient.temperature_c))
    rayleigh = (
        GRAVITY_M_PER_S2
        * abs(surface_k - ambient_k)
        / (0.5 * (surface_k + ambient_k))
        * height_m**3
        / (film.kinematic_viscosity_m2_per_s * film.thermal_diffusivity_m2_per_s)
    )
    nusselt = 0.68 + 0.670 * rayleigh**0.25 / (
        1.0 + (0.492 / film.prandtl) ** (9 / 16)
    ) ** (4 / 9)
    coefficient = nusselt * film.thermal_conductivity_w_per_m_k / height_m
    convection = coefficient * (surface_k - ambient_k)
    radiated = (
        emissivity * _STEFAN_BOLTZMANN * (surface_k**4 - ambient_k**4)
        if radiation
        else 0.0
    )
    return SurfaceFlux(
        total_w_per_m2=convection + radiated,
        convection_w_per_m2=convection,
        radiation_w_per_m2=radiated,
        evaporation_w_per_m2=0.0,
        evaporation_rate_kg_per_m2_s=0.0,
        convective_coefficient_w_per_m2_k=coefficient,
        rayleigh=rayleigh,
    )


def _moist_air_density(
    temperature_k: float, vapour_pressure_pa: float, pressure_pa: float
) -> float:
    return (pressure_pa - 0.378 * vapour_pressure_pa) / (
        _DRY_AIR_GAS_CONSTANT * temperature_k
    )


@dataclass(frozen=True)
class FluxTable:
    """Heat flux against surface temperature for one patch, one row per kelvin."""

    start_temperature_c: float
    rows: tuple[SurfaceFlux, ...]

    @property
    def temperatures_c(self) -> tuple[float, ...]:
        return tuple(self.start_temperature_c + i for i in range(len(self.rows)))

    @property
    def total_w_per_m2(self) -> tuple[float, ...]:
        return tuple(row.total_w_per_m2 for row in self.rows)

    def value(self, temperature_c: float, quantity: str = "total_w_per_m2") -> float:
        """Interpolate one quantity, holding the end values outside the table."""
        position = min(
            max(temperature_c - self.start_temperature_c, 0.0), len(self.rows) - 1.0
        )
        lower = min(int(position), len(self.rows) - 2)
        fraction = position - lower
        first = getattr(self.rows[lower], quantity)
        second = getattr(self.rows[lower + 1], quantity)
        return first + (second - first) * fraction

    def linearised(self, lower_c: float, upper_c: float) -> tuple[float, float, float]:
        """Best straight line ``h (T - T_ref)`` through the table over a range.

        Returns the coefficient in W/m2K, the reference temperature in Celsius and
        the largest departure of the line from the table in W/m2.
        """
        points = [
            (t, q)
            for t, q in zip(self.temperatures_c, self.total_w_per_m2, strict=True)
            if lower_c - 1e-9 <= t <= upper_c + 1e-9
        ]
        if len(points) < 2:
            raise ValueError("the linearisation range must cover two table rows")
        mean_t = sum(t for t, _ in points) / len(points)
        mean_q = sum(q for _, q in points) / len(points)
        slope = sum((t - mean_t) * (q - mean_q) for t, q in points) / sum(
            (t - mean_t) ** 2 for t, _ in points
        )
        slope = max(slope, 1e-6)
        reference = mean_t - mean_q / slope
        worst = max(abs(slope * (t - reference) - q) for t, q in points)
        return slope, reference, worst

    def equilibrium_temperature_c(self) -> float | None:
        """Temperature at which this surface neither gains nor loses heat."""
        totals = self.total_w_per_m2
        for i in range(len(totals) - 1):
            if totals[i] <= 0.0 < totals[i + 1]:
                fraction = -totals[i] / (totals[i + 1] - totals[i])
                return self.start_temperature_c + i + fraction
        return None


# ----------------------------------------------------------------------- mesh


@dataclass(frozen=True)
class VesselMesh:
    """Cell counts for the five blocks of the wedge mesh."""

    radial_cells: int = 64
    depth_cells: int = 44
    base_cells: int = 14
    wall_cells: int = 6
    upper_wall_cells: int = 52

    def __post_init__(self) -> None:
        for name in (
            "radial_cells",
            "depth_cells",
            "base_cells",
            "wall_cells",
            "upper_wall_cells",
        ):
            if int(getattr(self, name)) < 3:
                raise ValueError(f"{name} must be at least 3")

    @classmethod
    def for_geometry(
        cls, geometry: VesselGeometry, *, radial_cells: int = 64
    ) -> VesselMesh:
        """Size every block from one number: cells across the free-surface radius.

        64 is the reference resolution; 45 halves the cell count and runs about
        four times faster, which is the pair to use for a mesh check.
        """
        if radial_cells < 8:
            raise ValueError("radial_cells must be at least 8")
        size = geometry.free_surface_radius_m / radial_cells
        upper = geometry.height_m - geometry.liquid_depth_m
        return cls(
            radial_cells=radial_cells,
            depth_cells=max(8, round(1.3 * geometry.liquid_depth_m / size)),
            base_cells=max(4, round(0.85 * geometry.base_thickness_m / size)),
            wall_cells=max(3, round(1.3 * geometry.wall_thickness_m / size)),
            upper_wall_cells=max(4, round(upper / (1.9 * size))),
        )

    @property
    def liquid_cells(self) -> int:
        return self.radial_cells * self.depth_cells

    @property
    def wall_region_cells(self) -> int:
        return self.radial_cells * self.base_cells + self.wall_cells * (
            self.base_cells + self.depth_cells + self.upper_wall_cells
        )


# ---------------------------------------------------------- well-mixed estimate


@dataclass(frozen=True)
class LumpedEstimate:
    """Cooling curve if liquid and wall stayed at one uniform temperature.

    With no internal resistance the surfaces are as hot as they can be, so this
    is the fastest cooling the air-side model allows. A CFD run that cools
    faster than this has an error in it.
    """

    times_s: tuple[float, ...]
    temperatures_c: tuple[float, ...]
    start_temperature_c: float
    heat_capacity_j_per_k: float
    initial_heat_loss_w: float

    def time_to_temperature(self, target_c: float) -> float | None:
        return _first_crossing(self.times_s, self.temperatures_c, target_c)


# ----------------------------------------------------------------------- case


@dataclass
class VesselCoolingCase:
    """Conjugate natural-convection cooling of water in an open vessel.

    Writing the case needs neither OpenFOAM nor a compiler. Running it needs an
    ESI (openfoam.com) OpenFOAM with ``chtMultiRegionFoam``; ``flux_boundary``
    chooses between the exact tabulated flux, which is compiled at run time and
    so needs the OpenFOAM development tools and a non-root user, and a
    linearised flux that needs neither.
    """

    geometry: VesselGeometry
    ambient: Ambient
    liquid_temperature_c: float
    wall_temperature_c: float | None = None
    wall_material: SolidMaterial = SODA_LIME_GLASS
    properties: PropertySource | None = None
    support_coefficient_w_per_m2_k: float = 5.0
    liquid_emissivity: float = 0.95
    evaporation: bool = True
    end_time_s: float = 3600.0
    write_interval_s: float = 60.0
    max_time_step_s: float = 0.25
    mesh: VesselMesh | None = None
    flux_boundary: str = "coded"
    wedge_angle_deg: float = 5.0
    flavour: str = "legacy"
    extra_notes: tuple[str, ...] = ()
    _cache: dict[str, Any] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.flavour != "legacy":
            raise ValueError(
                "only flavour='legacy' (ESI openfoam.com, chtMultiRegionFoam) is "
                "generated; OpenFOAM.org v11+ needs a foamMultiRun case that this "
                "writer does not produce"
            )
        if self.flux_boundary not in {"coded", "linearised"}:
            raise ValueError("flux_boundary must be 'coded' or 'linearised'")
        if self.wall_temperature_c is None:
            self.wall_temperature_c = self.liquid_temperature_c
        if self.properties is None:
            self.properties = NeqSimWaterAir(self.ambient.pressure_pa)
        if self.mesh is None:
            self.mesh = VesselMesh.for_geometry(self.geometry)
        _require_positive("end_time_s", self.end_time_s)
        _require_positive("write_interval_s", self.write_interval_s)
        _require_positive("max_time_step_s", self.max_time_step_s)
        if self.support_coefficient_w_per_m2_k < 0.0:
            raise ValueError("support_coefficient_w_per_m2_k must not be negative")
        if not 0.0 <= self.liquid_emissivity <= 1.0:
            raise ValueError("liquid_emissivity must be between 0 and 1")
        if not 1.0 <= self.wedge_angle_deg <= 10.0:
            raise ValueError("wedge_angle_deg must be between 1 and 10 degrees")

        saturation = self.properties.saturation_pressure_pa
        for name, value in (
            ("liquid_temperature_c", self.liquid_temperature_c),
            ("wall_temperature_c", self.wall_temperature_c),
            ("ambient temperature_c", self.ambient.temperature_c),
        ):
            if not isfinite(value) or value < 1.0:
                raise ValueError(
                    f"{name} must be at least 1 C; freezing is not modelled"
                )
            if (
                saturation(value + 5.0)
                >= _MAX_VAPOUR_FRACTION * self.ambient.pressure_pa
            ):
                raise ValueError(
                    f"{name} = {value:.1f} C is too close to boiling at "
                    f"{self.ambient.pressure_pa:.0f} Pa for this model"
                )

    # ------------------------------------------------------------- derived data

    @property
    def table_range_c(self) -> tuple[int, int]:
        """Surface temperatures the flux tables and property fits must cover.

        Evaporation can pull the liquid well below room temperature, so the range
        extends 15 K under the coldest starting value.
        """
        coldest = min(
            self.liquid_temperature_c,
            self.wall_temperature_c,
            self.ambient.temperature_c,
        )
        hottest = max(
            self.liquid_temperature_c,
            self.wall_temperature_c,
            self.ambient.temperature_c,
        )
        return max(0, floor(coldest) - 15), ceil(hottest) + 5

    @property
    def liquid_polynomials(self) -> LiquidPolynomials:
        if "polynomials" not in self._cache:
            lower, upper = self.table_range_c
            self._cache["polynomials"] = fit_liquid_polynomials(
                self.properties, max(lower, 0.5), upper
            )
        return self._cache["polynomials"]

    @property
    def flux_tables(self) -> dict[str, FluxTable]:
        """Flux against surface temperature for the four surfaces that meet air."""
        if "tables" not in self._cache:
            lower, upper = self.table_range_c
            temperatures = [float(t) for t in range(lower, upper + 1)]
            geometry = self.geometry
            shared = {"ambient": self.ambient, "properties": self.properties}
            surface = tuple(
                free_surface_flux(
                    t,
                    characteristic_length_m=geometry.free_surface_radius_m / 2.0,
                    emissivity=self.liquid_emissivity,
                    evaporation=self.evaporation,
                    **shared,
                )
                for t in temperatures
            )
            outer = tuple(
                vertical_wall_flux(
                    t,
                    height_m=geometry.outer_height_m,
                    emissivity=self.wall_material.emissivity,
                    **shared,
                )
                for t in temperatures
            )
            inner = tuple(
                vertical_wall_flux(
                    t,
                    height_m=geometry.outer_height_m,
                    emissivity=self.wall_material.emissivity,
                    radiation=False,
                    **shared,
                )
                for t in temperatures
            )
            support = self.support_coefficient_w_per_m2_k
            base = tuple(
                SurfaceFlux(
                    total_w_per_m2=support * (t - self.ambient.temperature_c),
                    convection_w_per_m2=support * (t - self.ambient.temperature_c),
                    radiation_w_per_m2=0.0,
                    evaporation_w_per_m2=0.0,
                    evaporation_rate_kg_per_m2_s=0.0,
                    convective_coefficient_w_per_m2_k=support,
                    rayleigh=0.0,
                )
                for t in temperatures
            )
            self._cache["tables"] = {
                _PATCH_SURFACE: FluxTable(float(lower), surface),
                _PATCH_OUTER: FluxTable(float(lower), outer),
                _PATCH_INNER: FluxTable(float(lower), inner),
                _PATCH_BASE: FluxTable(float(lower), base),
            }
        return self._cache["tables"]

    @property
    def patch_areas_m2(self) -> dict[str, float]:
        geometry = self.geometry
        return {
            _PATCH_SURFACE: geometry.free_surface_area_m2,
            _PATCH_OUTER: geometry.outer_wall_area_m2,
            _PATCH_INNER: geometry.dry_inner_wall_area_m2,
            _PATCH_BASE: geometry.base_area_m2,
        }

    @property
    def liquid_mass_kg(self) -> float:
        density = self.liquid_polynomials.evaluate(
            self.liquid_temperature_c
        ).density_kg_per_m3
        return density * self.geometry.liquid_volume_m3

    @property
    def wall_mass_kg(self) -> float:
        return self.wall_material.density_kg_per_m3 * self.geometry.wall_volume_m3

    @property
    def liquid_rayleigh(self) -> float:
        """Rayleigh number of the liquid, on its depth and the start-to-room difference."""
        mean = 0.5 * (self.liquid_temperature_c + self.ambient.temperature_c)
        liquid = self.liquid_polynomials.evaluate(mean)
        expansion = abs(self.liquid_polynomials.expansion_coefficient_per_k(mean))
        return (
            GRAVITY_M_PER_S2
            * expansion
            * abs(self.liquid_temperature_c - self.ambient.temperature_c)
            * self.geometry.liquid_depth_m**3
            / (
                liquid.kinematic_viscosity_m2_per_s
                * liquid.thermal_diffusivity_m2_per_s
            )
        )

    def validity_warnings(self) -> tuple[str, ...]:
        """Conditions under which the generated case should not be trusted as is."""
        warnings: list[str] = []
        rayleigh = self.liquid_rayleigh
        if rayleigh > _LAMINAR_RAYLEIGH_LIMIT:
            warnings.append(
                f"The liquid Rayleigh number is {rayleigh:.2g}, above the "
                f"{_LAMINAR_RAYLEIGH_LIMIT:.0e} where natural convection turns "
                "turbulent. This case is laminar and will under-predict mixing."
            )
        worst = max(self.liquid_polynomials.max_error.values())
        if worst > 0.01:
            warnings.append(
                f"A liquid property polynomial departs {worst:.1%} from the tabulated "
                "values; narrow the temperature range."
            )
        ratio = self.geometry.bottom_radius_m / self.geometry.free_surface_radius_m
        if ratio < 0.4:
            warnings.append(
                f"The inner bottom is only {ratio:.0%} of the free-surface radius. "
                "The single liquid block will be strongly skewed; check checkMesh "
                "before trusting the result."
            )
        if max(self.liquid_temperature_c, self.wall_temperature_c) > 70.0:
            warnings.append(
                "Above about 70 C the vapour leaving the surface is no longer a small "
                "perturbation of the air; treat the evaporation rate as approximate."
            )
        if self.flux_boundary == "linearised":
            lower, upper = self._linearisation_range()
            _, _, worst_flux = self.flux_tables[_PATCH_SURFACE].linearised(lower, upper)
            start = self.flux_tables[_PATCH_SURFACE].value(self.liquid_temperature_c)
            warnings.append(
                "flux_boundary='linearised' replaces each flux table by a straight "
                f"line; on the free surface that is off by up to {worst_flux:.0f} W/m2 "
                f"(starting flux {start:.0f} W/m2). Use it for screening only."
            )
        return tuple(warnings)

    def lumped_estimate(self, *, time_step_s: float = 1.0) -> LumpedEstimate:
        """Integrate the well-mixed limit over the same duration as the case."""
        _require_positive("time_step_s", time_step_s)
        tables, areas = self.flux_tables, self.patch_areas_m2
        polynomials = self.liquid_polynomials
        liquid_capacity = (
            self.liquid_mass_kg
            * polynomials.evaluate(self.liquid_temperature_c).heat_capacity_j_per_kg_k
        )
        wall_capacity = self.wall_mass_kg * self.wall_material.heat_capacity_j_per_kg_k
        capacity = liquid_capacity + wall_capacity
        start = (
            liquid_capacity * self.liquid_temperature_c
            + wall_capacity * self.wall_temperature_c
        ) / capacity

        def loss(temperature_c: float) -> float:
            return sum(
                tables[name].value(temperature_c) * areas[name] for name in areas
            )

        steps = ceil(self.end_time_s / time_step_s)
        step = self.end_time_s / steps
        times = [0.0]
        temperatures = [start]
        temperature = start
        for index in range(1, steps + 1):
            k1 = -loss(temperature) / capacity
            k2 = -loss(temperature + 0.5 * step * k1) / capacity
            k3 = -loss(temperature + 0.5 * step * k2) / capacity
            k4 = -loss(temperature + step * k3) / capacity
            temperature += step * (k1 + 2.0 * k2 + 2.0 * k3 + k4) / 6.0
            times.append(index * step)
            temperatures.append(temperature)
        return LumpedEstimate(
            times_s=tuple(times),
            temperatures_c=tuple(temperatures),
            start_temperature_c=start,
            heat_capacity_j_per_k=capacity,
            initial_heat_loss_w=loss(start),
        )

    def basis(self) -> dict[str, Any]:
        """Everything the case was built from, for the record and for the reader."""
        geometry = self.geometry
        polynomials = self.liquid_polynomials
        tables = self.flux_tables
        surface = tables[_PATCH_SURFACE]
        lumped = self.lumped_estimate()
        reference = [
            t
            for t in sorted(
                {
                    self.ambient.temperature_c,
                    self.liquid_temperature_c,
                    0.5 * (self.ambient.temperature_c + self.liquid_temperature_c),
                }
            )
        ]
        return {
            "case": "open-vessel conjugate natural-convection cooling",
            "property_models": self.properties.describe(),
            "inputs": {
                "liquid": "water",
                "liquid_start_c": self.liquid_temperature_c,
                "wall_start_c": self.wall_temperature_c,
                "ambient_c": self.ambient.temperature_c,
                "ambient_relative_humidity": self.ambient.relative_humidity,
                "ambient_pressure_pa": self.ambient.pressure_pa,
                "wall_material": {
                    "name": self.wall_material.name,
                    "density_kg_per_m3": self.wall_material.density_kg_per_m3,
                    "heat_capacity_j_per_kg_k": self.wall_material.heat_capacity_j_per_kg_k,
                    "thermal_conductivity_w_per_m_k": (
                        self.wall_material.thermal_conductivity_w_per_m_k
                    ),
                    "emissivity": self.wall_material.emissivity,
                },
                "liquid_emissivity": self.liquid_emissivity,
                "support_coefficient_w_per_m2_k": self.support_coefficient_w_per_m2_k,
                "evaporation": self.evaporation,
            },
            "geometry": {
                "inner_profile_m": [list(point) for point in geometry.profile],
                "liquid_depth_m": geometry.liquid_depth_m,
                "wall_thickness_m": geometry.wall_thickness_m,
                "base_thickness_m": geometry.base_thickness_m,
                "liquid_volume_m3": geometry.liquid_volume_m3,
                "wall_volume_m3": geometry.wall_volume_m3,
                "free_surface_radius_m": geometry.free_surface_radius_m,
                "patch_areas_m2": self.patch_areas_m2,
            },
            "masses_kg": {"liquid": self.liquid_mass_kg, "wall": self.wall_mass_kg},
            "liquid_properties": {
                f"{t:g}C": _properties_dict(self.properties.liquid(t))
                for t in reference
            },
            "air_properties": {
                f"{t:g}C": _properties_dict(self.properties.air(t)) for t in reference
            },
            "saturation_pressure_pa": {
                f"{t:g}C": self.properties.saturation_pressure_pa(t) for t in reference
            },
            "latent_heat_j_per_kg": {
                f"{t:g}C": self.properties.latent_heat_j_per_kg(t) for t in reference
            },
            "liquid_polynomials_in_kelvin": {
                "temperature_range_c": list(polynomials.temperature_range_c),
                "density": list(polynomials.density),
                "viscosity": list(polynomials.viscosity),
                "thermal_conductivity": list(polynomials.thermal_conductivity),
                "heat_capacity": list(polynomials.heat_capacity),
                "max_relative_error": polynomials.max_error,
            },
            "flux_tables": {
                "temperature_c": list(surface.temperatures_c),
                "total_w_per_m2": {
                    name: list(table.total_w_per_m2) for name, table in tables.items()
                },
                "free_surface_split": {
                    key: [getattr(row, key) for row in surface.rows]
                    for key in (
                        "convection_w_per_m2",
                        "radiation_w_per_m2",
                        "evaporation_w_per_m2",
                        "evaporation_rate_kg_per_m2_s",
                    )
                },
            },
            "screening": {
                "liquid_rayleigh": self.liquid_rayleigh,
                "free_surface_equilibrium_c": surface.equilibrium_temperature_c(),
                "well_mixed_start_c": lumped.start_temperature_c,
                "well_mixed_initial_heat_loss_w": lumped.initial_heat_loss_w,
                "heat_capacity_j_per_k": lumped.heat_capacity_j_per_k,
            },
            "mesh": {
                "wedge_angle_deg": self.wedge_angle_deg,
                "radial_cells": self.mesh.radial_cells,
                "depth_cells": self.mesh.depth_cells,
                "base_cells": self.mesh.base_cells,
                "wall_cells": self.mesh.wall_cells,
                "upper_wall_cells": self.mesh.upper_wall_cells,
                "liquid_cells": self.mesh.liquid_cells,
                "wall_region_cells": self.mesh.wall_region_cells,
            },
            "solver": {
                "application": "chtMultiRegionFoam",
                "flux_boundary": self.flux_boundary,
                "end_time_s": self.end_time_s,
                "write_interval_s": self.write_interval_s,
            },
            "assumptions": list(self._assumptions()),
            "warnings": list(self.validity_warnings()),
        }

    def _assumptions(self) -> tuple[str, ...]:
        support = self.support_coefficient_w_per_m2_k
        return (
            "Axisymmetric; the vessel is a body of revolution standing upright.",
            "Liquid flow is laminar; the free surface is flat, shear-free and fixed.",
            "The liquid level does not fall as water evaporates.",
            (
                "The air is not meshed: it acts through heat flux as a function of "
                "the local surface temperature, from natural-convection correlations "
                "for still air."
            ),
            (
                "Evaporation uses the heat and mass transfer analogy with a "
                "film-theory correction; the room humidity is uniform and constant."
            ),
            (
                "The dry inner wall above the liquid sees room air and exchanges no "
                "net radiation with the rest of the cavity."
            ),
            (
                f"The underside loses heat through a constant coefficient of "
                f"{support:g} W/m2K to a support at room temperature."
            ),
            "Wall properties are constant; liquid properties follow temperature only.",
            *self.extra_notes,
        )

    # ------------------------------------------------------------------ writing

    def commands(self) -> tuple[str, ...]:
        """The commands that mesh and solve the case, in order."""
        return (
            "blockMesh",
            "splitMeshRegions -cellZones -overwrite",
            f"checkMesh -region {_LIQUID}",
            f"checkMesh -region {_WALL}",
            "chtMultiRegionFoam",
        )

    def write(
        self, case_dir: str | Path, *, overwrite: bool = False
    ) -> tuple[str, ...]:
        """Write the whole case tree and return the relative paths written."""
        root = Path(case_dir)
        if root.exists():
            if not overwrite:
                raise FileExistsError(
                    f"{root} already exists; pass overwrite=True to replace it"
                )
            shutil.rmtree(root)

        files = self._files()
        for relative, text in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return tuple(sorted(files))

    def run(
        self,
        case_dir: str | Path,
        *,
        timeout_seconds: float | None = None,
        bashrc: str | None = None,
    ) -> RunOutcome:
        """Mesh and solve the case, or report that OpenFOAM is unavailable.

        A transient natural-convection solve takes roughly as long as the time it
        simulates, so there is no default time limit. Each command writes its
        output to ``log.<command>`` in the case directory.
        """
        environment = detect_openfoam(bashrc=bashrc)
        if environment is None:
            return RunOutcome(
                status="not_executed",
                steps=(),
                environment="none",
                message=(
                    "OpenFOAM was not found. The case has been written and can be run "
                    "elsewhere with: " + " && ".join(self.commands())
                ),
            )

        root = Path(case_dir)
        steps: list[RunStep] = []
        for command in self.commands():
            step = _run_logged(command, root, environment, timeout_seconds)
            steps.append(step)
            if not step.succeeded:
                return RunOutcome(
                    status="failed",
                    steps=tuple(steps),
                    environment=environment,
                    message=_explain_failure(command, step, root),
                )
        return RunOutcome(
            status="completed",
            steps=tuple(steps),
            environment=environment,
            message="All case commands completed.",
        )

    def _files(self) -> dict[str, str]:
        pressure = self.ambient.pressure_pa
        files = {
            "system/blockMeshDict": self._block_mesh_dict(),
            "system/controlDict": self._control_dict(),
            "system/fvSchemes": _foam_file("dictionary", "system", "fvSchemes")
            + "ddtSchemes {}\ngradSchemes {}\ndivSchemes {}\nlaplacianSchemes {}\n"
            "interpolationSchemes {}\nsnGradSchemes {}\n",
            "system/fvSolution": _foam_file("dictionary", "system", "fvSolution")
            + "PIMPLE\n{\n    nOuterCorrectors 1;\n}\n",
            f"system/{_LIQUID}/fvSchemes": _foam_file(
                "dictionary", f"system/{_LIQUID}", "fvSchemes"
            )
            + _LIQUID_SCHEMES,
            f"system/{_LIQUID}/fvSolution": self._liquid_solution(),
            f"system/{_WALL}/fvSchemes": _foam_file(
                "dictionary", f"system/{_WALL}", "fvSchemes"
            )
            + _WALL_SCHEMES,
            f"system/{_WALL}/fvSolution": _foam_file(
                "dictionary", f"system/{_WALL}", "fvSolution"
            )
            + _WALL_SOLUTION,
            "constant/regionProperties": _foam_file(
                "dictionary", "constant", "regionProperties"
            )
            + f"regions\n(\n    fluid ({_LIQUID})\n    solid ({_WALL})\n);\n",
            "constant/g": self._gravity("constant"),
            f"constant/{_LIQUID}/g": self._gravity(f"constant/{_LIQUID}"),
            f"constant/{_LIQUID}/hRef": self._reference_height(),
            f"constant/{_LIQUID}/turbulenceProperties": _foam_file(
                "dictionary", f"constant/{_LIQUID}", "turbulenceProperties"
            )
            + "simulationType  laminar;\n",
            f"constant/{_LIQUID}/thermophysicalProperties": self._liquid_thermo(),
            f"constant/{_WALL}/thermophysicalProperties": self._wall_thermo(),
            f"0/{_LIQUID}/T": self._liquid_temperature_field(),
            f"0/{_LIQUID}/U": self._field(
                _LIQUID,
                "U",
                "volVectorField",
                "[0 1 -1 0 0 0 0]",
                "(0 0 0)",
                f"    {_PATCH_SURFACE}\n    {{\n        type            slip;\n    }}\n"
                + self._others(_LIQUID, (_PATCH_SURFACE,), "type            noSlip;"),
            ),
            f"0/{_LIQUID}/p_rgh": self._field(
                _LIQUID,
                "p_rgh",
                "volScalarField",
                "[1 -1 -2 0 0 0 0]",
                f"{pressure:.10g}",
                self._others(
                    _LIQUID,
                    (),
                    f"type            fixedFluxPressure;\n        value           "
                    f"uniform {pressure:.10g};",
                ),
            ),
            f"0/{_LIQUID}/p": self._pressure_field(_LIQUID),
            f"0/{_WALL}/T": self._wall_temperature_field(),
            f"0/{_WALL}/p": self._pressure_field(_WALL),
            _BASIS_FILE: json.dumps(self.basis(), indent=2) + "\n",
            "README_case.md": self._readme(),
        }
        for region in (_LIQUID, _WALL):
            files[f"constant/{region}/radiationProperties"] = (
                _foam_file("dictionary", f"constant/{region}", "radiationProperties")
                + "radiation       off;\nradiationModel  none;\n"
            )
        return files

    # --------------------------------------------------------------------- mesh

    def _block_mesh_dict(self) -> str:
        geometry, mesh = self.geometry, self.mesh
        half_angle = radians(self.wedge_angle_deg / 2.0)
        depth, top = geometry.liquid_depth_m, geometry.height_m
        wall, base = geometry.wall_thickness_m, geometry.base_thickness_m
        r_bottom = geometry.bottom_radius_m
        r_surface = geometry.free_surface_radius_m
        r_rim = geometry.inner_radius(top)

        points = {
            "A0": (0.0, -base),
            "A1": (0.0, 0.0),
            "A2": (0.0, depth),
            "B0": (r_bottom, -base),
            "B1": (r_bottom, 0.0),
            "B2": (r_surface, depth),
            "B3": (r_rim, top),
            "C0": (r_bottom + wall, -base),
            "C1": (r_bottom + wall, 0.0),
            "C2": (r_surface + wall, depth),
            "C3": (r_rim + wall, top),
        }

        def xyz(radius: float, height: float, sign: int) -> str:
            return (
                f"({radius * cos(half_angle):.15e} {height:.15e} "
                f"{sign * radius * sin(half_angle):.15e})"
            )

        vertices: list[str] = []
        index: dict[tuple[str, int], int] = {}
        for name, (radius, height) in points.items():
            if radius == 0.0:
                index[(name, -1)] = index[(name, 1)] = len(vertices)
                vertices.append(xyz(0.0, height, 1))
            else:
                for sign in (-1, 1):
                    index[(name, sign)] = len(vertices)
                    vertices.append(xyz(radius, height, sign))

        def hexa(a: str, b: str, c: str, d: str) -> list[int]:
            names = (a, b, c, d)
            return [index[(n, -1)] for n in names] + [index[(n, 1)] for n in names]

        # Cells are packed towards the free surface, the bottom and the wall, where
        # the thermal boundary layers sit.
        vertical = "((0.5 0.5 3) (0.5 0.5 0.3333))"
        radial = "((0.6 0.5 1) (0.4 0.5 0.3))"
        n_r, n_z, n_b = mesh.radial_cells, mesh.depth_cells, mesh.base_cells
        n_w, n_u = mesh.wall_cells, mesh.upper_wall_cells
        blocks = {
            "liquid": (
                hexa("A1", "B1", "B2", "A2"),
                _LIQUID,
                n_r,
                n_z,
                radial,
                vertical,
            ),
            "baseCentre": (
                hexa("A0", "B0", "B1", "A1"),
                _WALL,
                n_r,
                n_b,
                radial,
                "0.4",
            ),
            "baseRim": (hexa("B0", "C0", "C1", "B1"), _WALL, n_w, n_b, "1", "0.4"),
            "wallLower": (hexa("B1", "C1", "C2", "B2"), _WALL, n_w, n_z, "1", vertical),
            "wallUpper": (hexa("B2", "C2", "C3", "B3"), _WALL, n_w, n_u, "1", "4"),
        }
        corners = {
            "left": (0, 4, 7, 3),
            "right": (1, 2, 6, 5),
            "bottom": (0, 1, 5, 4),
            "top": (3, 7, 6, 2),
            "back": (0, 3, 2, 1),
            "front": (4, 5, 6, 7),
        }

        def face(block: str, side: str) -> str:
            ids = blocks[block][0]
            return "(" + " ".join(str(ids[i]) for i in corners[side]) + ")"

        def edge(start: str, end: str, offset: float, sign: int) -> str:
            lower, upper = points[start][1], points[end][1]
            heights = {z for z, _ in geometry.profile_between(lower, upper)}
            heights.update(lower + (upper - lower) * i / 40 for i in range(1, 40))
            inside = sorted(z for z in heights if lower < z < upper)
            path = " ".join(
                xyz(geometry.inner_radius(z) + offset, z, sign) for z in inside
            )
            return f"    polyLine {index[(start, sign)]} {index[(end, sign)]} ({path})"

        edges = [
            edge(start, end, offset, sign)
            for start, end, offset in (
                ("B1", "B2", 0.0),
                ("B2", "B3", 0.0),
                ("C1", "C2", wall),
                ("C2", "C3", wall),
            )
            for sign in (-1, 1)
        ]
        patches = {
            "axis": ("empty", [face("liquid", "left"), face("baseCentre", "left")]),
            _PATCH_SURFACE: ("wall", [face("liquid", "top")]),
            _PATCH_INNER: ("wall", [face("wallUpper", "left")]),
            _PATCH_OUTER: (
                "wall",
                [
                    face("wallUpper", "top"),
                    face("wallUpper", "right"),
                    face("wallLower", "right"),
                    face("baseRim", "right"),
                ],
            ),
            _PATCH_BASE: (
                "wall",
                [face("baseCentre", "bottom"), face("baseRim", "bottom")],
            ),
            "front": ("wedge", [face(name, "front") for name in blocks]),
            "back": ("wedge", [face(name, "back") for name in blocks]),
        }

        block_text = "\n".join(
            f"    hex ({' '.join(map(str, ids))}) {zone} ({nx} {ny} 1) "
            f"simpleGrading ({gx} {gy} 1)"
            for ids, zone, nx, ny, gx, gy in blocks.values()
        )
        patch_text = "\n".join(
            f"    {name}\n    {{\n        type {kind};\n        faces\n        (\n"
            + "\n".join(f"            {entry}" for entry in faces)
            + "\n        );\n    }"
            for name, (kind, faces) in patches.items()
        )
        return (
            _foam_file("dictionary", "system", "blockMeshDict")
            + "// Axisymmetric wedge: x is radius, y is height above the inner bottom.\n"
            + "scale 1;\n\nvertices\n(\n    "
            + "\n    ".join(vertices)
            + "\n);\n\nblocks\n(\n"
            + block_text
            + "\n);\n\nedges\n(\n"
            + "\n".join(edges)
            + "\n);\n\nboundary\n(\n"
            + patch_text
            + "\n);\n"
        )

    # ---------------------------------------------------------------- constants

    def _gravity(self, location: str) -> str:
        return _foam_file("uniformDimensionedVectorField", location, "g") + (
            "dimensions      [0 1 -2 0 0 0 0];\n"
            f"value           (0 -{GRAVITY_M_PER_S2} 0);\n"
        )

    def _liquid_thermo(self) -> str:
        polynomials = self.liquid_polynomials
        lower, upper = polynomials.temperature_range_c
        models = self.properties.describe()
        header = _foam_file(
            "dictionary", f"constant/{_LIQUID}", "thermophysicalProperties"
        )
        return header + _fill(
            _LIQUID_THERMO,
            MODEL=f"{models['liquid']} ({models['source']})",
            RANGE=f"{lower:g} to {upper:g} C",
            RHO=_coefficients(polynomials.density),
            CP=_coefficients(polynomials.heat_capacity),
            MU=_coefficients(polynomials.viscosity),
            KAPPA=_coefficients(polynomials.thermal_conductivity),
        )

    def _wall_thermo(self) -> str:
        material = self.wall_material
        header = _foam_file(
            "dictionary", f"constant/{_WALL}", "thermophysicalProperties"
        )
        return header + _fill(
            _WALL_THERMO,
            MATERIAL=material.name,
            KAPPA=f"{material.thermal_conductivity_w_per_m_k:.8g}",
            CP=f"{material.heat_capacity_j_per_kg_k:.8g}",
            RHO=f"{material.density_kg_per_m3:.8g}",
        )

    # ------------------------------------------------------------------- system

    def _control_dict(self) -> str:
        interface = f"{_LIQUID}_to_{_WALL}"
        monitors = [
            _monitor_entry("liquidMeanT", "volFieldValue", _LIQUID, _VOLUME_MEAN),
            _monitor_entry("wallMeanT", "volFieldValue", _WALL, _VOLUME_MEAN),
            _monitor_entry("liquidMinMax", "fieldMinMax", _LIQUID, _MIN_MAX),
            _patch_monitor("surfaceT", _LIQUID, _PATCH_SURFACE, "areaAverage", "T"),
            _heat_flux_field(
                "liquidWallHeatFlux", _LIQUID, (_PATCH_SURFACE, interface)
            ),
            _heat_flux_field(
                "wallWallHeatFlux", _WALL, (_PATCH_OUTER, _PATCH_INNER, _PATCH_BASE)
            ),
        ]
        monitors += [
            _patch_monitor(name, region, patch, "areaIntegrate", "wallHeatFlux")
            for name, region, patch in _HEAT_MONITORS
        ]
        return _foam_file("dictionary", "system", "controlDict") + _fill(
            _CONTROL_DICT,
            END=f"{self.end_time_s:.10g}",
            WRITE=f"{self.write_interval_s:.10g}",
            MAXDT=f"{self.max_time_step_s:.10g}",
            FUNCTIONS="\n".join(monitors),
        )

    @property
    def _pressure_reference(self) -> tuple[float, float]:
        """Radius and height of the cell that fixes the pressure level.

        The liquid is a closed domain, so one cell has to carry the pressure
        level. It sits in the quiet middle of the liquid, and the reference
        height for the hydrostatic split is set to the same height: pinning the
        level in a cell whose density is changing, with a non-zero head, acts as
        a small pressure error there and drives a spurious jet. At the surface
        on the axis that jet was several times the real flow.
        """
        geometry = self.geometry
        radius = 0.5 * min(geometry.bottom_radius_m, geometry.free_surface_radius_m)
        return radius, 0.5 * geometry.liquid_depth_m

    def _reference_height(self) -> str:
        return _foam_file(
            "uniformDimensionedScalarField", f"constant/{_LIQUID}", "hRef"
        ) + (
            "dimensions      [0 1 0 0 0 0 0];\n"
            f"value           {self._pressure_reference[1]:.8g};\n"
        )

    def _liquid_solution(self) -> str:
        header = _foam_file("dictionary", f"system/{_LIQUID}", "fvSolution")
        return header + _fill(
            _LIQUID_SOLUTION,
            RADIUS=f"{self._pressure_reference[0]:.8g}",
            HEIGHT=f"{self._pressure_reference[1]:.8g}",
            PRESSURE=f"{self.ambient.pressure_pa:.10g}",
        )

    # ------------------------------------------------------------------- fields

    def _field(
        self,
        region: str,
        name: str,
        class_name: str,
        dimensions: str,
        internal: str,
        body: str,
    ) -> str:
        return (
            _foam_file(class_name, f"0/{region}", name)
            + f"dimensions      {dimensions};\n"
            + f"internalField   uniform {internal};\n\n"
            + "boundaryField\n{\n"
            + "    front\n    {\n        type            wedge;\n    }\n"
            + "    back\n    {\n        type            wedge;\n    }\n"
            + "    axis\n    {\n        type            empty;\n    }\n"
            + body
            + "}\n"
        )

    def _others(self, region: str, handled: Sequence[str], entry: str) -> str:
        """One entry for every remaining patch, including the ones split off empty."""
        other = _WALL if region == _LIQUID else _LIQUID
        names = [
            name
            for name in (
                _PATCH_SURFACE,
                _PATCH_INNER,
                _PATCH_OUTER,
                _PATCH_BASE,
                f"{region}_to_{other}",
            )
            if name not in handled
        ]
        return f'    "({"|".join(names)})"\n    {{\n        {entry}\n    }}\n'

    def _pressure_field(self, region: str) -> str:
        pressure = f"{self.ambient.pressure_pa:.10g}"
        return self._field(
            region,
            "p",
            "volScalarField",
            "[1 -1 -2 0 0 0 0]",
            pressure,
            self._others(
                region,
                (),
                f"type            calculated;\n        value           uniform {pressure};",
            ),
        )

    def _liquid_temperature_field(self) -> str:
        start = self.liquid_temperature_c + _KELVIN
        interface = f"{_LIQUID}_to_{_WALL}"
        body = (
            f"    {_PATCH_SURFACE}\n"
            + self._flux_entry(_PATCH_SURFACE, start, "fluidThermo")
            + f"    {interface}\n"
            + _coupled_entry(start, "fluidThermo")
            + self._others(
                _LIQUID, (_PATCH_SURFACE, interface), "type            zeroGradient;"
            )
        )
        return self._field(
            _LIQUID, "T", "volScalarField", "[0 0 0 1 0 0 0]", f"{start:.10g}", body
        )

    def _wall_temperature_field(self) -> str:
        start = self.wall_temperature_c + _KELVIN
        interface = f"{_WALL}_to_{_LIQUID}"
        body = "".join(
            f"    {patch}\n" + self._flux_entry(patch, start, "solidThermo")
            for patch in (_PATCH_OUTER, _PATCH_INNER, _PATCH_BASE)
        )
        body += f"    {interface}\n" + _coupled_entry(start, "solidThermo")
        body += self._others(
            _WALL,
            (_PATCH_OUTER, _PATCH_INNER, _PATCH_BASE, interface),
            "type            zeroGradient;",
        )
        return self._field(
            _WALL, "T", "volScalarField", "[0 0 0 1 0 0 0]", f"{start:.10g}", body
        )

    def _linearisation_range(self) -> tuple[float, float]:
        low = min(self.ambient.temperature_c, self.liquid_temperature_c)
        high = max(
            self.ambient.temperature_c,
            self.liquid_temperature_c,
            self.wall_temperature_c,
        )
        return floor(low) - 2.0, ceil(high)

    def _flux_entry(self, patch: str, start_k: float, kappa_method: str) -> str:
        table = self.flux_tables[patch]
        if self.flux_boundary == "linearised":
            lower, upper = self._linearisation_range()
            coefficient, reference, _ = table.linearised(lower, upper)
            return (
                "    {\n"
                "        type            externalWallHeatFluxTemperature;\n"
                "        mode            coefficient;\n"
                f"        h               constant {coefficient:.8g};\n"
                f"        Ta              constant {reference + _KELVIN:.8g};\n"
                f"        kappaMethod     {kappa_method};\n"
                f"        value           uniform {start_k:.10g};\n"
                "    }\n"
            )
        values = ", ".join(f"{q:.6f}" for q in table.total_w_per_m2)
        return (
            _CODED_FLUX.replace("@NAME@", patch)
            .replace("@START@", f"{start_k:.10g}")
            .replace("@ORIGIN@", f"{table.start_temperature_c + _KELVIN:.10g}")
            .replace("@COUNT@", str(len(table.rows)))
            .replace("@VALUES@", values)
        )

    def _readme(self) -> str:
        lumped = self.lumped_estimate()
        room = (
            f"{self.ambient.temperature_c:g} C and "
            f"{self.ambient.relative_humidity:.0%} relative humidity"
        )
        lines = [
            "# Open-vessel cooling case",
            "",
            "Generated by the NeqSim cfd-coupling skill (`cfd_coupling.vessel_cooling`).",
            "",
            (
                f"- Water at {self.liquid_temperature_c:g} C, wall "
                f"({self.wall_material.name}) at {self.wall_temperature_c:g} C, "
                f"room at {room}."
            ),
            (
                f"- Liquid {self.geometry.liquid_volume_m3 * 1e6:.1f} ml "
                f"({self.liquid_mass_kg * 1e3:.1f} g); "
                f"wall {self.wall_mass_kg * 1e3:.1f} g."
            ),
            f"- Properties: {self.properties.describe()['source']}.",
            f"- Well-mixed limit loses {lumped.initial_heat_loss_w:.2f} W at the start.",
            "",
            "Run, as a normal user:",
            "",
            "```",
            *self.commands(),
            "```",
            "",
            f"Inputs, property fits, flux tables and assumptions are in `{_BASIS_FILE}`.",
        ]
        warnings = self.validity_warnings()
        if warnings:
            lines += ["", "Warnings:", "", *[f"- {text}" for text in warnings]]
        return "\n".join(lines) + "\n"


def _coupled_entry(start_k: float, kappa_method: str) -> str:
    return (
        "    {\n"
        "        type            compressible::turbulentTemperatureRadCoupledMixed;\n"
        "        Tnbr            T;\n"
        f"        kappaMethod     {kappa_method};\n"
        f"        value           uniform {start_k:.10g};\n"
        "    }\n"
    )


def _coefficients(values: Sequence[float]) -> str:
    padded = list(values) + [0.0] * (8 - len(values))
    return "(" + " ".join(f"{value:.16e}" for value in padded) + ")"


def _fill(template: str, **tokens: str) -> str:
    for name, value in tokens.items():
        template = template.replace(f"@{name}@", value)
    return template


def _monitor_entry(name: str, kind: str, region: str, body: str) -> str:
    return _fill(_MONITOR, NAME=name, TYPE=kind, REGION=region, BODY=body)


def _patch_monitor(
    name: str, region: str, patch: str, operation: str, field_name: str
) -> str:
    body = _fill(_PATCH_VALUE, PATCH=patch, OPERATION=operation, FIELD=field_name)
    return _monitor_entry(name, "surfaceFieldValue", region, body)


def _heat_flux_field(name: str, region: str, patches: Sequence[str]) -> str:
    body = _fill(_HEAT_FLUX_FIELD, PATCHES=" ".join(patches))
    return _monitor_entry(name, "wallHeatFlux", region, body)


# Heat-rate monitor name, region and patch; the reader uses the same table.
_HEAT_MONITORS = (
    ("heatFreeSurface", _LIQUID, _PATCH_SURFACE),
    ("heatLiquidToWall", _LIQUID, f"{_LIQUID}_to_{_WALL}"),
    ("heatOuterWall", _WALL, _PATCH_OUTER),
    ("heatInnerWall", _WALL, _PATCH_INNER),
    ("heatBase", _WALL, _PATCH_BASE),
)


def _properties_dict(properties: ThermalProperties) -> dict[str, float]:
    return {
        "density_kg_per_m3": properties.density_kg_per_m3,
        "viscosity_pa_s": properties.viscosity_pa_s,
        "thermal_conductivity_w_per_m_k": properties.thermal_conductivity_w_per_m_k,
        "heat_capacity_j_per_kg_k": properties.heat_capacity_j_per_kg_k,
    }


# ------------------------------------------------------------------ execution


def _run_logged(
    command: str, case_dir: Path, environment: str, timeout_seconds: float | None
) -> RunStep:
    """Run one command with its output in a log file rather than in memory.

    A transient solve prints tens of megabytes; capturing that is wasteful and
    hides progress from anyone watching the case directory.
    """
    if environment == "path":
        argv: list[str] = shlex.split(command)
    else:
        argv = [
            "bash",
            "-lc",
            f"source {shlex.quote(environment)} >/dev/null 2>&1 && {command}",
        ]
    log_path = case_dir / ("log." + re.sub(r"[^0-9A-Za-z]+", "_", command).strip("_"))
    try:
        with log_path.open("w", encoding="utf-8") as log_file:
            completed = subprocess.run(
                argv,
                check=False,
                cwd=str(case_dir),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except subprocess.TimeoutExpired:
        return RunStep(
            command=command,
            returncode=None,
            stdout_tail=_log_tail(log_path),
            stderr_tail=f"stopped after the {timeout_seconds:g} s time limit",
        )
    except (OSError, subprocess.SubprocessError) as error:
        return RunStep(
            command=command, returncode=None, stdout_tail="", stderr_tail=str(error)
        )
    return RunStep(
        command=command,
        returncode=completed.returncode,
        stdout_tail=_log_tail(log_path),
        stderr_tail="",
    )


def _log_tail(path: Path, size: int = 8192) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - size))
            return _tail(handle.read().decode("utf-8", errors="replace"))
    except OSError:
        return ""


def _explain_failure(command: str, step: RunStep, case_dir: Path) -> str:
    text = step.stdout_tail + step.stderr_tail
    log_name = "log." + re.sub(r"[^0-9A-Za-z]+", "_", command).strip("_")
    try:
        text += (case_dir / log_name).read_text(encoding="utf-8", errors="replace")[
            -20000:
        ]
    except OSError:
        pass
    if "administrator rights" in text:
        return (
            f"'{command}' refused to compile the coded flux boundary as root. Run as "
            "a normal user, or build the case with flux_boundary='linearised'."
        )
    if "wmake" in text or ("dynamicCode" in text and "FOAM FATAL" in text):
        return (
            f"'{command}' could not compile the coded flux boundary; this OpenFOAM "
            "installation lacks the development tools. Use an image that includes "
            "them, or build the case with flux_boundary='linearised'."
        )
    if "time limit" in step.stderr_tail:
        return (
            f"'{command}' was stopped by the time limit. Restart it in the case "
            "directory to continue from the last written time."
        )
    return f"'{command}' failed; inspect {log_name} in the case directory."


# -------------------------------------------------------------------- results


@dataclass(frozen=True)
class VesselCoolingResults:
    """Time histories read back from a solved case.

    Temperatures are in Celsius. Heat rates are for the whole vessel, in watts,
    positive when heat leaves the liquid or the wall through that surface.
    """

    times_s: tuple[float, ...]
    liquid_mean_c: tuple[float, ...]
    liquid_min_c: tuple[float, ...]
    liquid_max_c: tuple[float, ...]
    surface_mean_c: tuple[float, ...]
    wall_mean_c: tuple[float, ...]
    max_velocity_m_per_s: tuple[float, ...]
    heat_rate_w: dict[str, tuple[float, ...]]
    heat_lost_j: dict[str, float]
    free_surface_split_j: dict[str, float]
    evaporated_mass_kg: float | None
    warnings: tuple[str, ...]

    @property
    def end_time_s(self) -> float:
        return self.times_s[-1]

    def time_to_liquid_temperature(self, target_c: float) -> float | None:
        """First time the mean liquid temperature reaches a target, or ``None``."""
        return _first_crossing(self.times_s, self.liquid_mean_c, target_c)

    def at(self, time_s: float) -> dict[str, float]:
        """Mean liquid, surface and wall temperature at a time, by interpolation."""
        return {
            "liquid_mean_c": _interpolate(self.times_s, self.liquid_mean_c, time_s),
            "surface_mean_c": _interpolate(self.times_s, self.surface_mean_c, time_s),
            "wall_mean_c": _interpolate(self.times_s, self.wall_mean_c, time_s),
        }

    @property
    def total_heat_lost_j(self) -> float:
        """Heat that left through the four surfaces that meet air or the support."""
        return sum(
            self.heat_lost_j.get(name, 0.0)
            for name in (_PATCH_SURFACE, _PATCH_OUTER, _PATCH_INNER, _PATCH_BASE)
        )


def read_vessel_cooling_results(case_dir: str | Path) -> VesselCoolingResults:
    """Read the monitors of a solved vessel-cooling case.

    Raises ``FileNotFoundError`` when the case has not been run. The split of the
    free-surface heat into convection, radiation and evaporation is rebuilt from
    the flux table at the area-mean surface temperature, so it is approximate
    while the surface temperature is strongly non-uniform.
    """
    root = Path(case_dir)
    basis_path = root / _BASIS_FILE
    basis = (
        json.loads(basis_path.read_text(encoding="utf-8"))
        if basis_path.is_file()
        else {}
    )
    warnings: list[str] = []

    liquid = _monitor(root, _LIQUID, "liquidMeanT")
    if not liquid:
        raise FileNotFoundError(
            f"no solver monitors under {root / 'postProcessing'}; run the case first"
        )
    times = tuple(row[0] for row in liquid)
    liquid_mean = tuple(row[1] - _KELVIN for row in liquid)

    def aligned(rows: list[list[float]], column: int, shift: float = 0.0):
        if not rows:
            return tuple(float("nan") for _ in times)
        xs = [row[0] for row in rows]
        ys = [row[column] - shift for row in rows]
        return tuple(_interpolate(xs, ys, t) for t in times)

    extremes = _monitor(root, _LIQUID, "liquidMinMax")
    surface = _monitor(root, _LIQUID, "surfaceT")
    wall = _monitor(root, _WALL, "wallMeanT")

    wedge = float(basis.get("mesh", {}).get("wedge_angle_deg", 0.0))
    if wedge <= 0.0:
        wedge = 5.0
        warnings.append(
            f"{_BASIS_FILE} is missing, so a 5 degree wedge was assumed when scaling "
            "heat rates to the whole vessel."
        )
    scale = 360.0 / wedge

    heat_rate: dict[str, tuple[float, ...]] = {}
    heat_lost: dict[str, float] = {}
    for name, region, key in _HEAT_MONITORS:
        rows = _monitor(root, region, name)
        if not rows:
            continue
        # OpenFOAM reports heat entering the region as positive; report heat leaving.
        series = tuple(-value * scale for value in aligned(rows, 1))
        heat_rate[key] = series
        heat_lost[key] = _trapezoid(times, series, start=0.0)

    surface_mean = aligned(surface, 1, _KELVIN)
    split: dict[str, float] = {}
    evaporated: float | None = None
    table = basis.get("flux_tables", {})
    area = basis.get("geometry", {}).get("patch_areas_m2", {}).get(_PATCH_SURFACE)
    if table and area and surface:
        temperatures = table["temperature_c"]
        parts = table["free_surface_split"]
        for key, label in (
            ("convection_w_per_m2", "convection"),
            ("radiation_w_per_m2", "radiation"),
            ("evaporation_w_per_m2", "evaporation"),
        ):
            series = [
                _interpolate(temperatures, parts[key], t) * area for t in surface_mean
            ]
            split[label] = _trapezoid(times, series, start=0.0)
        rate = [
            _interpolate(temperatures, parts["evaporation_rate_kg_per_m2_s"], t) * area
            for t in surface_mean
        ]
        evaporated = _trapezoid(times, rate, start=0.0)

    return VesselCoolingResults(
        times_s=times,
        liquid_mean_c=liquid_mean,
        liquid_min_c=aligned(extremes, 1, _KELVIN),
        liquid_max_c=aligned(extremes, 2, _KELVIN),
        surface_mean_c=surface_mean,
        wall_mean_c=aligned(wall, 1, _KELVIN),
        max_velocity_m_per_s=aligned(extremes, 4),
        heat_rate_w=heat_rate,
        heat_lost_j=heat_lost,
        free_surface_split_j=split,
        evaporated_mass_kg=evaporated,
        warnings=tuple(warnings),
    )


def _monitor(root: Path, region: str, name: str) -> list[list[float]]:
    """All rows of one function object, merged across restarts and sorted by time."""
    folder = root / "postProcessing" / region / name
    if not folder.is_dir():
        return []
    rows: dict[float, list[float]] = {}
    for start in sorted(folder.iterdir(), key=lambda path: _as_float(path.name)):
        for data in sorted(start.glob("*.dat")):
            for line in data.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                tokens = re.sub(r"[()]", " ", line).split()
                try:
                    values = [float(token) for token in tokens]
                except ValueError:
                    continue
                if values:
                    rows[values[0]] = values
    return [rows[time] for time in sorted(rows)]


def _as_float(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return float("inf")


def _interpolate(xs: Sequence[float], ys: Sequence[float], x: float) -> float:
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    upper = bisect_right(xs, x)
    x0, x1 = xs[upper - 1], xs[upper]
    return ys[upper - 1] + (ys[upper] - ys[upper - 1]) * (x - x0) / (x1 - x0)


def _trapezoid(xs: Sequence[float], ys: Sequence[float], *, start: float) -> float:
    """Integrate from ``start``, holding the first value back to that time."""
    total = ys[0] * (xs[0] - start)
    for i in range(1, len(xs)):
        total += 0.5 * (ys[i] + ys[i - 1]) * (xs[i] - xs[i - 1])
    return total


def _first_crossing(
    times: Sequence[float], values: Sequence[float], target: float
) -> float | None:
    if not times:
        return None
    falling = values[0] >= target
    if values[0] == target:
        return times[0]
    for i in range(1, len(times)):
        reached = values[i] <= target if falling else values[i] >= target
        if reached:
            span = values[i] - values[i - 1]
            fraction = (target - values[i - 1]) / span if span else 0.0
            return times[i - 1] + fraction * (times[i] - times[i - 1])
    return None
