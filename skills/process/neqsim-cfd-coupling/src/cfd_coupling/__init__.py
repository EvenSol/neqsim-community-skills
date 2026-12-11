"""Link NeqSim process simulations and engineering documents to CFD.

Six layers, usable together or separately:

``design_basis``
    Merge P&ID, tag register, datasheet, plant-data and estimated inputs into one
    traceable design basis, and report what is missing before meshing.
``boundary``
    Turn a flashed NeqSim fluid into single-phase CFD boundary conditions,
    turbulence inlet state, flow regime and the solver class that follows.
``multiphase``
    Take two phases and the interfacial tension from one flash, derive the
    superficial and mixture quantities, and screen which multiphase CFD model is
    defensible.
``openfoam``
    Write, run and read back a complete OpenFOAM case - steady single-phase, or
    transient volume of fluid.
``vessel_cooling``
    Cool or heat water in an open vessel: NeqSim water and air properties, an
    air-side heat-flux model with evaporation, and a conjugate natural-convection
    OpenFOAM case with a well-mixed bound.
``model``
    Gate a CFD study on quality, and convert local-versus-bulk results into the
    enhancement factors a one-dimensional model needs.
"""

from . import (
    explosion,
    verification,
)
from .boundary import (
    C_MU,
    CfdBoundaryConditions,
    FluidState,
    derive_boundary_conditions,
    fluid_state_from_neqsim,
    friction_velocity,
)
from .design_basis import (
    GEOMETRY_REQUIREMENTS,
    PROCESS_REQUIREMENTS,
    SOURCE_PRECEDENCE,
    CfdDesignBasis,
    FieldConflict,
    FieldRecord,
    build_design_basis,
    required_fields,
)
from .model import (
    AeroacousticReadinessResult,
    CfdCouplingModel,
    CfdEnhancementResult,
    CfdQualityResult,
    CfdWallResolutionResult,
)
from .multiphase import (
    GRAVITY_M_PER_S2,
    MultiphaseBoundaryConditions,
    MultiphaseState,
    derive_multiphase_conditions,
    multiphase_state_from_neqsim,
)
from .openfoam import (
    MeshSpec,
    OpenFoamCase,
    OpenFoamResults,
    RunOutcome,
    RunStep,
    VofOpenFoamCase,
    detect_openfoam,
    read_case_results,
)
from .vessel_cooling import (
    BOROSILICATE_GLASS,
    PORCELAIN,
    SODA_LIME_GLASS,
    STAINLESS_STEEL_304,
    Ambient,
    FluxTable,
    LiquidPolynomials,
    LumpedEstimate,
    NeqSimWaterAir,
    PropertySource,
    ReferenceWaterAir,
    SolidMaterial,
    SurfaceFlux,
    ThermalProperties,
    VesselCoolingCase,
    VesselCoolingResults,
    VesselGeometry,
    VesselMesh,
    fit_liquid_polynomials,
    free_surface_flux,
    read_vessel_cooling_results,
    vertical_wall_flux,
)

__all__ = [
    "BOROSILICATE_GLASS",
    "C_MU",
    "GEOMETRY_REQUIREMENTS",
    "GRAVITY_M_PER_S2",
    "PORCELAIN",
    "PROCESS_REQUIREMENTS",
    "SODA_LIME_GLASS",
    "SOURCE_PRECEDENCE",
    "STAINLESS_STEEL_304",
    "AeroacousticReadinessResult",
    "Ambient",
    "CfdBoundaryConditions",
    "CfdCouplingModel",
    "CfdDesignBasis",
    "CfdEnhancementResult",
    "CfdQualityResult",
    "CfdWallResolutionResult",
    "FieldConflict",
    "FieldRecord",
    "FluidState",
    "FluxTable",
    "LiquidPolynomials",
    "LumpedEstimate",
    "MeshSpec",
    "MultiphaseBoundaryConditions",
    "MultiphaseState",
    "NeqSimWaterAir",
    "OpenFoamCase",
    "OpenFoamResults",
    "PropertySource",
    "ReferenceWaterAir",
    "RunOutcome",
    "RunStep",
    "SolidMaterial",
    "SurfaceFlux",
    "ThermalProperties",
    "VesselCoolingCase",
    "VesselCoolingResults",
    "VesselGeometry",
    "VesselMesh",
    "VofOpenFoamCase",
    "build_design_basis",
    "derive_boundary_conditions",
    "derive_multiphase_conditions",
    "detect_openfoam",
    "explosion",
    "fit_liquid_polynomials",
    "fluid_state_from_neqsim",
    "free_surface_flux",
    "friction_velocity",
    "multiphase_state_from_neqsim",
    "read_case_results",
    "read_vessel_cooling_results",
    "required_fields",
    "verification",
    "vertical_wall_flux",
]
