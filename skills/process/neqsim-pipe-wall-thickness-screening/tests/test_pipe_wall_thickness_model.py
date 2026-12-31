import pytest

from pipe_wall_thickness_screening import PipeWallThicknessModel


def test_wall_thickness_model_ok_with_adequate_nominal() -> None:
    result = PipeWallThicknessModel().evaluate(
        design_pressure=50.0,
        outer_diameter=323.9,
        allowable_stress=138.0,
        nominal_thickness=12.7,
    )

    assert result.wall_thickness_warning == "ok"
    assert result.required_thickness_mm > result.pressure_design_thickness_mm
    assert result.thickness_margin_ratio >= 1.1
    assert result.assumptions


def test_wall_thickness_model_inadequate_when_thin() -> None:
    result = PipeWallThicknessModel().evaluate(
        design_pressure=250.0,
        outer_diameter=323.9,
        allowable_stress=138.0,
        nominal_thickness=4.0,
    )

    assert result.wall_thickness_warning == "inadequate"
    assert result.thickness_margin_ratio < 1.0


def test_wall_thickness_model_design_thickness_matches_formula() -> None:
    result = PipeWallThicknessModel().evaluate(
        design_pressure=100.0,
        outer_diameter=300.0,
        allowable_stress=138.0,
        weld_joint_factor=1.0,
        coefficient_y=0.4,
        corrosion_allowance=0.0,
        nominal_thickness=10.0,
    )

    p = 100.0 * 0.1
    expected = p * 300.0 / (2.0 * (138.0 * 1.0 + p * 0.4))
    assert result.pressure_design_thickness_mm == pytest.approx(expected, rel=1e-4)


def test_wall_thickness_model_rejects_negative_pressure() -> None:
    with pytest.raises(ValueError, match="design_pressure"):
        PipeWallThicknessModel().evaluate(
            design_pressure=-100.0,
            outer_diameter=323.9,
            allowable_stress=138.0,
            nominal_thickness=12.7,
        )


@pytest.mark.parametrize(
    ("nominal_thickness", "warning"),
    [(9.75, "inadequate"), (10.97, "watch"), (11.18, "watch"), (11.20, "ok")],
)
def test_default_warning_reserves_nominal_margin_for_wall_variation(
    nominal_thickness: float, warning: str
) -> None:
    result = PipeWallThicknessModel().evaluate(
        design_pressure=115.0,
        outer_diameter=168.3,
        allowable_stress=137.9,
        nominal_thickness=nominal_thickness,
    )

    assert result.required_thickness_mm == pytest.approx(9.7911)
    assert result.thickness_margin_ratio == pytest.approx(
        nominal_thickness / result.required_thickness_mm, abs=0.00006
    )
    assert result.wall_thickness_warning == warning
    if warning == "ok":
        assert nominal_thickness * 0.875 >= result.required_thickness_mm


def test_explicit_watch_threshold_preserves_project_override() -> None:
    result = PipeWallThicknessModel(watch_threshold=1.20).evaluate(
        design_pressure=115.0,
        outer_diameter=168.3,
        allowable_stress=137.9,
        nominal_thickness=11.20,
    )

    assert result.wall_thickness_warning == "watch"
    assert any("1.2" in assumption for assumption in result.assumptions)
