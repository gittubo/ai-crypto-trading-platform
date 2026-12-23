"""No test may be marked as expected to fail (T132, plan revision 1.30).

A failing test is evidence of a defect. Marking it as expected would let a commit pass the
gates while hiding one, so the marker is not allowed in any form: a decorator, an entry in
``pytestmark``, a call, or a name passed as a string.
"""

from __future__ import annotations

from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
MARKER = "x" + "fail"  # split, so that this file does not contain the word itself


def offenders(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{number}"
        for path in sorted(root.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if MARKER in line.lower()
    ]


def test_no_test_is_marked_as_expected_to_fail() -> None:
    assert offenders(TESTS) == []


@pytest.mark.parametrize(
    "line",
    [
        f"@pytest.mark.{MARKER}(reason='later')",
        f"pytestmark = [pytest.mark.{MARKER}]",
        f"pytest.{MARKER}('not yet')",
        f"request.node.add_marker('{MARKER}')",
    ],
)
def test_the_check_finds_every_form(tmp_path: Path, line: str) -> None:
    (tmp_path / "test_x.py").write_text(f"import pytest\n{line}\n", encoding="utf-8")
    assert offenders(tmp_path) == ["test_x.py:2"]
