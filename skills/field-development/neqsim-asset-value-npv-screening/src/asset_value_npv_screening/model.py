from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.util import find_spec
from math import isfinite

# Cumulative sums closer to zero than this (MUSD) count as zero.
_ZERO_MUSD = 1.0e-9


@dataclass(frozen=True)
class AssetValueResult:
    years: int
    discount_rate_fraction: float
    tax_rate_fraction: float
    net_cash_flow_musd: tuple[float, ...]
    discounted_cash_flow_musd: tuple[float, ...]
    cumulative_cash_flow_musd: tuple[float, ...]
    npv_musd: float
    irr_fraction: float | None
    payback_year: int | None
    discounted_payback_year: int | None
    total_capex_musd: float
    total_revenue_musd: float
    value_warning: str
    neqsim_available: bool
    assumptions: tuple[str, ...]
    irr_warning: str | None = None
    payback_note: str | None = None
    capex_depreciation_years: int | None = None
    annual_depreciation_musd: tuple[float, ...] = ()
    annual_tax_musd: tuple[float, ...] = ()
    undepreciated_capex_musd: float = 0.0
    unused_deduction_musd: float = 0.0
    fiscal_warning: str | None = None
    immediate_relief_pv_ceiling_musd: float | None = None


class AssetValueModel:
    """Educational discounted-cash-flow (DCF) asset-value screening placeholder.

    Builds a year-by-year net cash flow from revenue, OPEX, and a CAPEX schedule,
    applies a simple flat tax on positive operating profit (optionally after a
    straight-line deduction), discounts to a net
    present value (NPV), and estimates IRR and payback. It is a transparent
    placeholder only: real asset economics must come from the validated NeqSim
    field-development DCF utilities (``neqsim.process.util.fielddevelopment``) and
    the NeqSim MCP ``runFieldEconomics`` workflow, with a qualified commercial
    review.
    """

    def __init__(self) -> None:
        pass

    def evaluate(
        self,
        *,
        annual_revenue_musd: Sequence[float],
        annual_opex_musd: Sequence[float] | float,
        capex_schedule_musd: Sequence[float] | float,
        discount_rate_fraction: float = 0.08,
        tax_rate_fraction: float = 0.0,
        capex_depreciation_years: int | None = None,
    ) -> AssetValueResult:
        revenue = self._normalize_series("annual_revenue_musd", annual_revenue_musd)
        years = len(revenue)
        if years == 0:
            raise ValueError("annual_revenue_musd must contain at least one year")
        opex = self._broadcast("annual_opex_musd", annual_opex_musd, years)
        capex = self._broadcast_capex("capex_schedule_musd", capex_schedule_musd, years)
        self._require_fraction("discount_rate_fraction", discount_rate_fraction)
        self._require_fraction("tax_rate_fraction", tax_rate_fraction)

        if capex_depreciation_years is not None and (
            type(capex_depreciation_years) is not int or capex_depreciation_years <= 0
        ):
            raise ValueError(
                "capex_depreciation_years must be a positive integer or None"
            )

        # Each investment vintage starts its deduction in the following year.
        # Taxes have a zero floor: unused deductions do not carry forward.
        depreciation = [0.0] * years
        if capex_depreciation_years is not None:
            for t in range(years):
                depreciation[t] = (
                    sum(capex[max(0, t - capex_depreciation_years) : t])
                    / capex_depreciation_years
                )
        net = []
        taxes = []
        unused_deduction = 0.0
        for r, o, c, d in zip(revenue, opex, capex, depreciation):
            operating_profit = r - o
            tax = tax_rate_fraction * max(0.0, operating_profit - d)
            taxes.append(tax)
            net.append(operating_profit - tax - c)
            unused_deduction += max(0.0, d - max(0.0, operating_profit))

        discounted = [
            cf / ((1.0 + discount_rate_fraction) ** (t + 1)) for t, cf in enumerate(net)
        ]
        npv = sum(discounted)

        cumulative = []
        running = 0.0
        for cf in net:
            running += cf
            cumulative.append(running)

        payback_year, payback_note = self._payback_year(cumulative, capex)
        discounted_payback_year, _ = self._payback_year(
            self._running_sum(discounted), capex
        )
        irr, irr_warning = self._irr(net, discount_rate_fraction)

        total_capex = sum(capex)
        total_revenue = sum(revenue)
        warning = self._value_warning(npv)
        undepreciated = max(0.0, total_capex - sum(depreciation))
        fiscal_warning = None
        immediate_ceiling = None
        if capex_depreciation_years is None:
            tax_basis = "Tax is a flat rate applied only to positive operating profit (revenue - OPEX)."
            if tax_rate_fraction > 0.0 and total_capex > 0.0:
                immediate_ceiling = tax_rate_fraction * sum(
                    c / ((1.0 + discount_rate_fraction) ** (t + 1))
                    for t, c in enumerate(capex)
                )
                fiscal_warning = (
                    "No investment relief is modelled. Do not use this tax basis for a commercial "
                    "decision; check the applicable fiscal terms. The immediate-relief PV ceiling "
                    "is a hypothetical upper bound for deductions of this CAPEX, not an NPV estimate."
                )
            tax_limits = "No inflation, depreciation, uplift, ring-fencing, financing, or working capital is modelled."
        else:
            tax_basis = (
                f"Tax is a flat rate on positive operating profit after straight-line CAPEX "
                f"deduction over {capex_depreciation_years} years starting the year after each spend."
            )
            tax_limits = (
                "No inflation, uplift, loss carryforward or refunds, ring-fencing, financing, "
                "or working capital is modelled; this is not a jurisdiction-specific fiscal regime."
            )
            if tax_rate_fraction > 0.0 and (
                undepreciated > _ZERO_MUSD or unused_deduction > _ZERO_MUSD
            ):
                fiscal_warning = (
                    "Some CAPEX deductions are outside the modelled horizon or unused against "
                    "positive operating profit. No carryforward or refund is modelled."
                )

        return AssetValueResult(
            years=years,
            discount_rate_fraction=round(discount_rate_fraction, 4),
            tax_rate_fraction=round(tax_rate_fraction, 4),
            net_cash_flow_musd=tuple(round(v, 3) for v in net),
            discounted_cash_flow_musd=tuple(round(v, 3) for v in discounted),
            cumulative_cash_flow_musd=tuple(round(v, 3) for v in cumulative),
            npv_musd=round(npv, 3),
            irr_fraction=None if irr is None else round(irr, 4),
            payback_year=payback_year,
            discounted_payback_year=discounted_payback_year,
            total_capex_musd=round(total_capex, 3),
            total_revenue_musd=round(total_revenue, 3),
            value_warning=warning,
            neqsim_available=find_spec("neqsim") is not None,
            assumptions=(
                "Educational discounted-cash-flow (DCF) screening placeholder only.",
                "Net cash flow = revenue - OPEX - tax - CAPEX, evaluated per year.",
                tax_basis,
                "Cash flows are discounted at year-end; year 1 is the first discounting period.",
                tax_limits,
                (
                    "IRR is the discount rate that zeroes NPV, searched from 0 % up to 500 % "
                    "and then from 0 % down to -90 %; see irr_warning."
                ),
                (
                    "Payback is the first year the cumulative sum is back at zero after it "
                    "was negative; None if the project ends with a negative sum."
                ),
                "Use NeqSim field-development DCF and MCP runFieldEconomics for real asset economics.",
            ),
            irr_warning=irr_warning,
            payback_note=payback_note,
            capex_depreciation_years=capex_depreciation_years,
            annual_depreciation_musd=tuple(round(v, 3) for v in depreciation),
            annual_tax_musd=tuple(round(v, 3) for v in taxes),
            undepreciated_capex_musd=round(undepreciated, 3),
            unused_deduction_musd=round(unused_deduction, 3),
            fiscal_warning=fiscal_warning,
            immediate_relief_pv_ceiling_musd=(
                None if immediate_ceiling is None else round(immediate_ceiling, 3)
            ),
        )

    @staticmethod
    def _value_warning(npv_musd: float) -> str:
        if npv_musd < 0.0:
            return "high"
        if npv_musd == 0.0:
            return "watch"
        return "ok"

    @staticmethod
    def _payback_year(
        cumulative: Sequence[float], capex: Sequence[float]
    ) -> tuple[int | None, str | None]:
        """Return the payback year, or ``None`` and the reason."""
        if cumulative[-1] < -_ZERO_MUSD:
            return None, "never: the cumulative cash flow is negative at the end"
        was_negative = False
        for t, value in enumerate(cumulative):
            if value < -_ZERO_MUSD:
                was_negative = True
            elif was_negative:
                return t + 1, None
        # Never negative: the first investment is repaid in the year it is made.
        for t, spend in enumerate(capex):
            if spend > 0.0:
                return t + 1, None
        return None, "no investment to pay back"

    @staticmethod
    def _running_sum(series: Sequence[float]) -> list[float]:
        out = []
        running = 0.0
        for value in series:
            running += value
            out.append(running)
        return out

    @classmethod
    def _irr(
        cls, net: Sequence[float], discount_rate: float
    ) -> tuple[float | None, str | None]:
        """Return the IRR and a warning, or ``None`` and the reason.

        A removal cost gives the NPV a second zero at a strongly negative rate, so
        rates from zero and up are searched first.
        """
        if not (any(cf > 0.0 for cf in net) and any(cf < 0.0 for cf in net)):
            return None, "undefined: the cash flow never changes sign"

        def npv_at(rate: float) -> float:
            return sum(cf / ((1.0 + rate) ** (t + 1)) for t, cf in enumerate(net))

        positive = [i * 0.005 for i in range(201)] + [
            1.0 + i * 0.02 for i in range(1, 201)
        ]
        negative = [-0.9 + i * 0.005 for i in range(181)]
        for rates in (positive, negative):
            roots = cls._roots(npv_at, rates)
            if roots:
                nearest = min(roots, key=lambda rate: abs(rate - discount_rate))
                return nearest, "multiple" if len(roots) > 1 else None
        return None, "undefined: NPV is not zero for any rate from -90 % to 500 %"

    @staticmethod
    def _roots(npv_at: Callable[[float], float], rates: Sequence[float]) -> list[float]:
        """Zeros of ``npv_at`` found by bisection between neighbouring rates."""
        roots = []
        values = [npv_at(rate) for rate in rates]
        for i in range(len(rates) - 1):
            low, high, f_low = rates[i], rates[i + 1], values[i]
            if f_low == 0.0:
                roots.append(low)
                continue
            if values[i + 1] == 0.0 or (f_low > 0.0) == (values[i + 1] > 0.0):
                continue
            for _ in range(60):
                mid = 0.5 * (low + high)
                if (npv_at(mid) > 0.0) == (f_low > 0.0):
                    low = mid
                else:
                    high = mid
            roots.append(0.5 * (low + high))
        if values[-1] == 0.0:
            roots.append(rates[-1])
        return roots

    @classmethod
    def _normalize_series(cls, name: str, series: Sequence[float]) -> list[float]:
        try:
            values = [float(v) for v in series]
        except TypeError as exc:  # pragma: no cover - defensive
            raise ValueError(f"{name} must be a sequence of numbers") from exc
        for v in values:
            if not isfinite(v):
                raise ValueError(f"{name} values must be finite")
        return values

    @classmethod
    def _broadcast(
        cls, name: str, value: Sequence[float] | float, years: int
    ) -> list[float]:
        if isinstance(value, (int, float)):
            cls._require_non_negative(name, float(value))
            return [float(value)] * years
        series = cls._normalize_series(name, value)
        if len(series) != years:
            raise ValueError(f"{name} length must match annual_revenue_musd length")
        for v in series:
            if v < 0.0:
                raise ValueError(f"{name} values must be non-negative")
        return series

    @classmethod
    def _broadcast_capex(
        cls, name: str, value: Sequence[float] | float, years: int
    ) -> list[float]:
        if isinstance(value, (int, float)):
            cls._require_non_negative(name, float(value))
            schedule = [0.0] * years
            schedule[0] = float(value)
            return schedule
        series = cls._normalize_series(name, value)
        if len(series) != years:
            raise ValueError(f"{name} length must match annual_revenue_musd length")
        for v in series:
            if v < 0.0:
                raise ValueError(f"{name} values must be non-negative")
        return series

    @staticmethod
    def _require_non_negative(name: str, value: float) -> None:
        if not isfinite(value):
            raise ValueError(f"{name} must be finite")
        if value < 0.0:
            raise ValueError(f"{name} must be non-negative")

    @staticmethod
    def _require_fraction(name: str, value: float) -> None:
        if not isfinite(value):
            raise ValueError(f"{name} must be finite")
        if not (0.0 <= value <= 1.0):
            raise ValueError(f"{name} must be between 0 and 1")
