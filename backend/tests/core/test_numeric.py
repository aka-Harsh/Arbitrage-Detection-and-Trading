from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from arbiter.core.numeric import D, ceil_to_step, floor_to_step, round_to_step, to_bps


def test_d_avoids_float_artefacts() -> None:
    assert D(0.1) == Decimal("0.1")
    assert D("1.2300") == Decimal("1.23")
    assert D(5) == Decimal(5)


@pytest.mark.parametrize("bad", ["abc", "nan", "inf", None])
def test_d_rejects_non_finite(bad: object) -> None:
    with pytest.raises(ValueError, match="not a"):
        D(bad)  # type: ignore[arg-type]


def test_step_rounding() -> None:
    step = Decimal("0.001")
    assert floor_to_step(Decimal("1.23456"), step) == Decimal("1.234")
    assert ceil_to_step(Decimal("1.23401"), step) == Decimal("1.235")
    assert round_to_step(Decimal("1.2345"), step) == Decimal("1.234")
    assert floor_to_step(Decimal("1.5"), Decimal(0)) == Decimal("1.5")


def test_to_bps_handles_zero_denominator() -> None:
    assert to_bps(Decimal(1), Decimal(0)) == 0
    assert to_bps(Decimal(1), Decimal(100)) == Decimal(100)


@given(
    st.decimals(min_value=0, max_value=10**6, places=8, allow_nan=False, allow_infinity=False),
    st.sampled_from([Decimal("0.1"), Decimal("0.001"), Decimal("0.00000001"), Decimal(5)]),
)
def test_floor_never_exceeds_value_and_is_multiple(value: Decimal, step: Decimal) -> None:
    floored = floor_to_step(value, step)
    assert floored <= value
    assert value - floored < step
    assert (floored / step) == (floored / step).to_integral_value()
