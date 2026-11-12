import pytest

from gorde.core.versions import Constraint, Version


def test_parse_from_tool_output() -> None:
    assert Version.parse("restic 0.19.1 compiled with go1.26.5") == Version((0, 19, 1))
    assert Version.parse("pg_dump (PostgreSQL) 17.11 (Homebrew)") == Version((17, 11))
    assert Version.parse("mysqldump  Ver 8.0.36 for Linux") == Version((8, 0, 36))


def test_comparison_pads_missing_components() -> None:
    assert Version((17,)) == Version((17, 0))
    assert Version((0, 14)) > Version((0, 13, 9))
    assert Version((0, 14)) < Version((1,))


def test_constraints() -> None:
    assert Constraint(">=14").satisfied_by(Version((17, 2)))
    assert not Constraint(">=14").satisfied_by(Version((13, 9)))
    assert Constraint(">=0.14,<2").satisfied_by(Version((0, 19, 1)))
    assert not Constraint(">=0.14,<2").satisfied_by(Version((2, 0)))
    assert Constraint("17").satisfied_by(Version((17, 5)))
    with pytest.raises(ValueError, match="bad version constraint"):
        Constraint("~>1").satisfied_by(Version((1,)))
