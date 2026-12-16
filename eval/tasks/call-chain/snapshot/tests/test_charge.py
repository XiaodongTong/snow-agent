import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pkg.entry import charge
from pkg.leaf import apply_rate


def test_charge_positive() -> None:
    assert charge(100) == 50


def test_apply_rate() -> None:
    assert apply_rate(100) == 50


def test_charge_negative() -> None:
    assert charge(-1) == 0


if __name__ == "__main__":
    test_charge_positive()
    test_apply_rate()
    test_charge_negative()
