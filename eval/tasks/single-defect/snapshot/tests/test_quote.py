import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.quote import quote_tax_cents


def test_quote_tax_cents() -> None:
    assert quote_tax_cents(1000) == 100


if __name__ == "__main__":
    test_quote_tax_cents()
