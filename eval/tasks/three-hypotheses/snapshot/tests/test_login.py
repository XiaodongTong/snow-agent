import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from svc.clock import offset_seconds
from svc.login import login
from svc.parser import flag_enabled


def test_ada_logs_in() -> None:
    assert login("ada") is True


def test_blank_rejected() -> None:
    assert login("  ") is False


def test_clock_is_zero() -> None:
    assert offset_seconds() == 0


def test_flag_yes() -> None:
    assert flag_enabled("yes") is True
    assert flag_enabled("no") is False


if __name__ == "__main__":
    test_ada_logs_in()
    test_blank_rejected()
    test_clock_is_zero()
    test_flag_yes()
