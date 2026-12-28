"""Reproduce the reported synthetic field and distinguish cash from tax basis."""

import pytest

from asset_value_npv_screening import AssetValueModel


def reported_field(rate, years=None):
    inputs = {
        "annual_revenue_musd": [0.0] + [600.0] * 9,
        "annual_opex_musd": [20.0] + [120.0] * 9,
        "capex_schedule_musd": [1400.0] + [0.0] * 9,
        "discount_rate_fraction": 0.08,
        "tax_rate_fraction": rate,
    }
    if years is not None:
        inputs["capex_depreciation_years"] = years
    return AssetValueModel().evaluate(**inputs)


def test_missing_relief_is_visible_without_changing_default_cashflows():
    result = reported_field(0.56)
    assert result.npv_musd == pytest.approx(-93.201, abs=0.001)
    assert "No investment relief" in result.fiscal_warning
    assert result.immediate_relief_pv_ceiling_musd == pytest.approx(
        0.56 * 1400 / 1.08, abs=0.001
    )
    assert result.value_warning == "high"
    assert result.undepreciated_capex_musd == 1400.0
    assert result.annual_tax_musd[1] == pytest.approx(268.8)


@pytest.mark.parametrize(
    "rate, expected",
    [
        (0.0, 1461.580),
        (0.22, 1048.720),
        (0.4, 710.925),
        (0.56, 410.663),
        (0.78, -2.197),
    ],
)
def test_straight_line_reproduces_independent_year_end_calculation(rate, expected):
    result = reported_field(rate, 9)
    yearly_tax = rate * (480.0 - 1400.0 / 9)
    independent = -1420.0 / 1.08 + sum(
        (480.0 - yearly_tax) / 1.08**t for t in range(2, 11)
    )
    assert result.npv_musd == pytest.approx(independent, abs=0.001)
    assert result.npv_musd == pytest.approx(expected, abs=0.001)
    assert result.annual_depreciation_musd[0] == 0
    assert result.annual_depreciation_musd[1:] == pytest.approx(
        [1400 / 9] * 9, abs=0.001
    )
    assert result.annual_tax_musd[1:] == pytest.approx([yearly_tax] * 9, abs=0.001)
    assert result.net_cash_flow_musd[0] == -1420.0
    assert result.undepreciated_capex_musd == 0.0
    assert result.unused_deduction_musd == 0.0
    assert result.fiscal_warning is None
    if rate == 0.0:
        assert result.net_cash_flow_musd == reported_field(0).net_cash_flow_musd


def test_late_investment_horizon_and_unused_deduction():
    result = AssetValueModel().evaluate(
        annual_revenue_musd=[0, 10, 100, 0],
        annual_opex_musd=0,
        capex_schedule_musd=[100, 60, 0, 50],
        discount_rate_fraction=0,
        tax_rate_fraction=0.5,
        capex_depreciation_years=2,
    )
    # Two vintages overlap in year 3; final-year spend has no deduction yet.
    assert result.annual_depreciation_musd == (0, 50, 80, 30)
    assert result.annual_tax_musd == (0, 0, 10, 0)
    assert result.net_cash_flow_musd == (-100, -50, 90, -50)
    assert result.undepreciated_capex_musd == 50
    assert result.unused_deduction_musd == 70
    assert "No carryforward or refund" in result.fiscal_warning


@pytest.mark.parametrize("years", [True, False, 0, -1, 2.5, "2"])
def test_invalid_depreciation_period_refused(years):
    with pytest.raises(ValueError, match="capex_depreciation_years"):
        reported_field(0.56, years)


def test_zero_tax_or_zero_capex_without_deduction_is_quiet():
    assert reported_field(0.0).fiscal_warning is None
    result = AssetValueModel().evaluate(
        annual_revenue_musd=[10],
        annual_opex_musd=0,
        capex_schedule_musd=0,
        tax_rate_fraction=0.78,
    )
    assert result.fiscal_warning is None
    assert result.immediate_relief_pv_ceiling_musd is None
