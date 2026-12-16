"""Fast tests of individual pieces, no git involved."""

import math
from pathlib import Path

import pytest

import Testing
from checkout import checkout_versions


# ---------- Testing.parse_type ----------

@pytest.mark.parametrize("text, expected", [
    ("int", int),
    ("str", str),
    ("list[int]", list[int]),
    ("Optional[float]", Testing.typing.Optional[float]),
])
def test_parse_type(text, expected):
    assert Testing.parse_type(text) == expected


def test_parse_type_rejects_nonsense():
    with pytest.raises(Testing.StrategyError):
        Testing.parse_type("not_a_type")


# ---------- Testing.same_outcome ----------

def test_nan_equals_nan():
    nan = float("nan")
    assert Testing.same_outcome(("returned", nan), ("returned", math.nan))


def test_return_vs_raise_differs():
    assert not Testing.same_outcome(("returned", None), ("raised", ValueError))


def test_different_exception_types_differ():
    assert not Testing.same_outcome(("raised", ValueError), ("raised", TypeError))


# ---------- Testing.compare with plain functions ----------

def square_a(x: int) -> int:
    return x * x


def square_b(x: int) -> int:
    return x ** 2


def abs_buggy(x: int) -> int:
    return x if x > 0 else x       # forgot to negate


def abs_ok(x: int) -> int:
    return abs(x)


def test_compare_equivalent():
    same, _ = Testing.compare(square_a, square_b, max_examples=50)
    assert same


def test_compare_different_reports_input():
    same, message = Testing.compare(abs_ok, abs_buggy, max_examples=50)
    assert not same
    assert "x=-1" in message


def test_inputs_are_copied_between_versions():
    """Both versions mutate their input; Version2 must still see the original."""
    def pop_last(xs: list[int]) -> int:
        n = len(xs)
        if xs:
            xs.pop()
        return n

    def del_last(xs: list[int]) -> int:
        n = len(xs)
        del xs[-1:]
        return n

    same, _ = Testing.compare(pop_last, del_last, max_examples=50)
    assert same


def test_mutating_an_input_with_same_result_passes_with_a_note():
    def sorted_copy(xs: list[int]) -> list[int]:
        return sorted(xs)

    def sorts_in_place(xs: list[int]) -> list[int]:
        xs.sort()
        return xs

    same, message = Testing.compare(sorted_copy, sorts_in_place, max_examples=50)
    assert same
    assert "Note: the parameters were changed differently, but the code still produces the same output" in message
    v1, v2 = message.splitlines()[-2:]
    assert v1.startswith("  Version1 left its arguments as xs=") and v1.endswith("(unchanged)")
    assert v2.startswith("  Version2 left its arguments as xs=") and v2.endswith("(changed)")


def test_no_note_when_arguments_end_up_the_same():
    same, message = Testing.compare(square_a, square_b, max_examples=50)
    assert same
    assert "Note" not in message


def test_different_result_still_fails_and_shows_changed_arguments():
    def total(xs: list[int]) -> int:
        return sum(xs)

    def total_and_clear(xs: list[int]) -> int:
        t = sum(xs) + (1 if xs else 0)      # wrong only for non-empty lists
        xs.clear()
        return t

    same, message = Testing.compare(total, total_and_clear, max_examples=50)
    assert not same
    assert "Version1 returned 0; left its arguments as xs=" in message
    assert "Version2 returned 1; left its arguments as xs=" in message


def test_nan_inside_an_unchanged_input_is_not_a_difference():
    def first(xs: list[float]) -> int:
        return len(xs)

    def second(xs: list[float]) -> int:
        return len(list(xs))

    same, _ = Testing.compare(first, second, max_examples=200)
    assert same


# ---------- checkout.checkout_versions ----------

def test_checkout_gives_both_commits_and_cleans_up(make_repo):
    repo = make_repo({"f.txt": "one"}, {"f.txt": "two"})
    with checkout_versions(repo, "v1", "v2") as (v1, v2):
        assert (Path(v1) / "f.txt").read_text() == "one"
        assert (Path(v2) / "f.txt").read_text() == "two"
        workdir = Path(v1).parent
    assert not workdir.exists()


def test_checkout_keep_leaves_files(make_repo):
    repo = make_repo({"f.txt": "one"}, {"f.txt": "two"})
    with checkout_versions(repo, "v1", "v2", keep=True) as (v1, _):
        workdir = Path(v1).parent
    try:
        assert workdir.exists()
    finally:
        import shutil
        shutil.rmtree(workdir)


# ---------- runner.VersionRunner ----------

def test_runner_times_out_then_keeps_working(tmp_path):
    from runner import VersionRunner

    (tmp_path / "m.py").write_text(
        "def f(x):\n    while x < 0:\n        pass\n    return x * 2\n"
    )
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=0.5) as run:
        assert run((3,), {})[0] == ("returned", 6)
        assert run((-1,), {})[0] == ("timed out", 0.5)
        assert run((4,), {})[0] == ("returned", 8)       # a fresh worker took over


def test_runner_sends_back_mutated_arguments(tmp_path):
    from runner import VersionRunner

    (tmp_path / "m.py").write_text(
        "def f(xs, *, tag):\n    xs.append(tag)\n    tag['seen'] = True\n    return None\n"
    )
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=5) as run:
        outcome, after = run(([1],), {"tag": {}})
    assert outcome == ("returned", None)
    assert after == (([1, {"seen": True}],), {"tag": {"seen": True}})


def test_runner_reports_exceptions_exits_and_crashes(tmp_path):
    from runner import VersionRunner

    (tmp_path / "m.py").write_text(
        "import os, sys\n"
        "def f(x):\n"
        "    if x == 0:\n        os._exit(3)\n"
        "    if x == 5:\n        sys.exit(7)\n"
        "    return 1 // (x - 1)\n"
    )
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=5) as run:
        assert run((1,), {})[0] == ("raised", "ZeroDivisionError")
        assert run((5,), {})[0] == ("exited", 7)
        assert run((0,), {})[0] == ("crashed", 3)
        assert run((2,), {})[0] == ("returned", 1)


def test_runner_reports_parameters(tmp_path):
    from runner import VersionRunner, decode_hint

    (tmp_path / "m.py").write_text("def f(a: int, b=2, *rest, c: str):\n    pass\n")
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=5) as run:
        params = {p["name"]: p for p in run.parameters}
    assert decode_hint(params["a"]["hint"]) is int
    assert params["b"]["has_default"] and params["b"]["hint"] is None
    assert params["rest"]["kind"] == "var"
    assert params["c"]["kind"] == "keyword"


def test_runner_reports_sys_exit_during_import(tmp_path):
    from loader import LoadError
    from runner import VersionRunner

    (tmp_path / "m.py").write_text("import sys\nsys.exit(4)\ndef f(): pass\n")
    with pytest.raises(LoadError, match="sys.exit"):
        VersionRunner(tmp_path, "m.py", "f", "V", timeout=5)
