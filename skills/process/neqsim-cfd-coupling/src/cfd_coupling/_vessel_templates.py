"""OpenFOAM dictionary templates for the open-vessel cooling case.

Kept as plain text so each generated file can be read and reviewed as OpenFOAM
input. ``@TOKEN@`` markers are filled in by :mod:`cfd_coupling.vessel_cooling`.
"""

_CODED_FLUX = """    {
        type            codedMixed;
        name            flux_@NAME@;
        refValue        uniform @START@;
        refGradient     uniform 0;
        valueFraction   uniform 0;
        value           uniform @START@;
        codeInclude
        #{
            #include "basicThermo.H"
        #};
        codeOptions
        #{
            -I$(LIB_SRC)/thermophysicalModels/basic/lnInclude \\
            -I$(LIB_SRC)/meshTools/lnInclude
        #};
        code
        #{
            // Heat flux leaving the surface [W/m2], tabulated every kelvin from
            // the origin temperature. Applied as a mixed condition linearised
            // about the current face temperature, which keeps the strongly
            // temperature-dependent evaporation term stable.
            static const scalar q[] = {@VALUES@};
            const label n = @COUNT@;
            const scalar origin = @ORIGIN@;
            const basicThermo& thermo =
                this->db().lookupObject<basicThermo>(basicThermo::dictName);
            const scalarField kDelta
            (
                thermo.kappa(this->patch().index())*this->patch().deltaCoeffs()
            );
            const scalarField& Ts = *this;
            forAll(Ts, i)
            {
                const scalar x =
                    min(max(Ts[i] - origin, scalar(0)), scalar(n - 1.001));
                const label j = label(x);
                const scalar slope = max(q[j + 1] - q[j], scalar(1e-3));
                const scalar qs = q[j] + slope*(x - j);
                this->refValue()[i] = Ts[i] - qs/slope;
                this->refGrad()[i] = 0;
                this->valueFraction()[i] = slope/(slope + kDelta[i]);
            }
        #};
    }
"""

_MONITOR = """    @NAME@
    {
        type            @TYPE@;
        libs            (fieldFunctionObjects);
        region          @REGION@;
@BODY@        log             no;
    }
"""

_EVERY_20_STEPS = """        writeControl    timeStep;
        writeInterval   20;
"""

_VOLUME_MEAN = """        operation       volAverage;
        fields          (T);
        writeFields     no;
""" + _EVERY_20_STEPS

_MIN_MAX = """        fields          (T U);
        location        no;
""" + _EVERY_20_STEPS

_PATCH_VALUE = """        regionType      patch;
        name            @PATCH@;
        operation       @OPERATION@;
        fields          (@FIELD@);
        writeFields     no;
""" + _EVERY_20_STEPS

# Evaluated every 20 steps so the patch integrals can use it, but written to disk
# only with the fields; otherwise it creates a time directory at every evaluation.
_HEAT_FLUX_FIELD = """        patches         (@PATCHES@);
        executeControl  timeStep;
        executeInterval 20;
        writeControl    writeTime;
"""

_CONTROL_DICT = """application     chtMultiRegionFoam;
startFrom       latestTime;
startTime       0;
stopAt          endTime;
endTime         @END@;
deltaT          0.005;
writeControl    adjustable;
writeInterval   @WRITE@;
purgeWrite      0;
writeFormat     ascii;
writePrecision  14;
writeCompression off;
timeFormat      general;
timePrecision   8;
runTimeModifiable yes;
adjustTimeStep  yes;
maxCo           0.8;
maxDi           500;
maxDeltaT       @MAXDT@;

functions
{
@FUNCTIONS@}
"""

_LIQUID_THERMO = """// Water from @MODEL@,
// fitted from @RANGE@ as polynomials in temperature [K].
thermoType
{
    type            heRhoThermo;
    mixture         pureMixture;
    transport       polynomial;
    thermo          hPolynomial;
    equationOfState icoPolynomial;
    specie          specie;
    energy          sensibleEnthalpy;
}

mixture
{
    specie
    {
        molWeight       18.015;
    }
    equationOfState
    {
        rhoCoeffs<8>    @RHO@;
    }
    thermodynamics
    {
        Hf              0;
        Sf              0;
        CpCoeffs<8>     @CP@;
    }
    transport
    {
        muCoeffs<8>     @MU@;
        kappaCoeffs<8>  @KAPPA@;
    }
}
"""

_WALL_THERMO = """// @MATERIAL@
thermoType
{
    type            heSolidThermo;
    mixture         pureMixture;
    transport       constIso;
    thermo          hConst;
    equationOfState rhoConst;
    specie          specie;
    energy          sensibleEnthalpy;
}

mixture
{
    specie
    {
        molWeight       60;
    }
    transport
    {
        kappa           @KAPPA@;
    }
    thermodynamics
    {
        Hf              0;
        Cp              @CP@;
    }
    equationOfState
    {
        rho             @RHO@;
    }
}
"""

_LIQUID_SCHEMES = """ddtSchemes
{
    default         Euler;
}

gradSchemes
{
    default         Gauss linear;
}

divSchemes
{
    default         none;
    div(phi,U)      Gauss linearUpwind grad(U);
    div(phi,K)      Gauss linear;
    div(phi,h)      Gauss limitedLinear 1;
    div(((rho*nuEff)*dev2(T(grad(U))))) Gauss linear;
}

laplacianSchemes
{
    default         Gauss linear corrected;
}

interpolationSchemes
{
    default         linear;
}

snGradSchemes
{
    default         corrected;
}
"""

_WALL_SCHEMES = """ddtSchemes
{
    default         Euler;
}

gradSchemes
{
    default         Gauss linear;
}

divSchemes
{
    default         none;
}

laplacianSchemes
{
    default         Gauss linear corrected;
}

interpolationSchemes
{
    default         linear;
}

snGradSchemes
{
    default         corrected;
}
"""

# Pressure uses a preconditioned conjugate-gradient solver: the near-wall cells are
# thin, and multigrid stalls on that aspect ratio. The liquid is a closed domain,
# so pressure also needs a reference level; the cell that carries it is chosen in
# vessel_cooling, together with a matching constant/liquid/hRef.
_LIQUID_SOLUTION = """solvers
{
    "rho.*"
    {
        solver          diagonal;
    }
    p_rgh
    {
        solver          PCG;
        preconditioner  DIC;
        tolerance       1e-8;
        relTol          0.01;
        maxIter         400;
    }
    p_rghFinal
    {
        $p_rgh;
        relTol          0;
    }
    "(U|h)"
    {
        solver          PBiCGStab;
        preconditioner  DILU;
        tolerance       1e-9;
        relTol          0.01;
    }
    "(U|h)Final"
    {
        $U;
        relTol          0;
    }
}

PIMPLE
{
    momentumPredictor yes;
    nCorrectors     2;
    nNonOrthogonalCorrectors 1;
    pRefPoint       (@RADIUS@ @HEIGHT@ 0);
    pRefValue       @PRESSURE@;
}

relaxationFactors
{
    equations
    {
        ".*"            1;
    }
}
"""

_WALL_SOLUTION = """solvers
{
    h
    {
        solver          PCG;
        preconditioner  DIC;
        tolerance       1e-9;
        relTol          0.01;
    }
    hFinal
    {
        $h;
        relTol          0;
    }
}

PIMPLE
{
    nNonOrthogonalCorrectors 1;
}
"""
