import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from calculator import add, divide, subtract, summarize  # noqa: E402


def test_add():
    assert add(2, 3) == 5


def test_subtract():
    assert subtract(10, 4) == 6


def test_divide():
    assert divide(10, 4) == 2.5


def test_divide_by_zero_raises():
    with pytest.raises(ZeroDivisionError):
        divide(1, 0)


def test_summarize():
    assert summarize([1, 2, 3]) == {"count": 3, "total": 6, "mean": 2.0}


def test_summarize_empty():
    assert summarize([]) == {"count": 0, "total": 0.0, "mean": 0.0}


@pytest.mark.skip(reason="demonstrates skipped-test reporting")
def test_not_implemented_yet():
    raise AssertionError("never runs")
