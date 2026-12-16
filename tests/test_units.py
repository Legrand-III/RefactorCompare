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
        result = run(([1],), {"tag": {}})
    assert result.outcome == ("returned", None)
    assert result.after == (([1, {"seen": True}],), {"tag": {"seen": True}})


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
    from runner import VersionRunner
    from usertypes import UserTypes
    decode_hint = UserTypes().hint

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



def test_runner_captures_printed_output_and_exception_message(tmp_path):
    from runner import VersionRunner

    (tmp_path / "m.py").write_text(
        "import sys\n"
        "def f(x):\n"
        "    print('got', x)\n"
        "    print('careful', file=sys.stderr)\n"
        "    if x < 0:\n        raise ValueError(f'negative: {x}')\n"
        "    return x\n"
    )
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=5) as run:
        ok = run((2,), {})
        bad = run((-1,), {})
    assert (ok.stdout, ok.stderr, ok.message) == ("got 2\n", "careful\n", None)
    assert bad.outcome == ("raised", "ValueError")
    assert bad.message == "negative: -1"


def test_runner_result_after_timeout_has_no_output(tmp_path):
    from runner import VersionRunner

    (tmp_path / "m.py").write_text("def f():\n    print('start')\n    while True:\n        pass\n")
    with VersionRunner(tmp_path, "m.py", "f", "V", timeout=0.3) as run:
        result = run((), {})
    assert result.outcome == ("timed out", 0.3)
    assert result.stdout is None and result.after is None


# ---------- printed output ----------

def quiet(x: int) -> int:
    return x


def chatty(x: int) -> int:
    print("debug:", x)
    return x


def test_different_printed_output_fails():
    same, message = Testing.compare(quiet, chatty, max_examples=20)
    assert not same
    assert "Smallest input found: (x=0)" in message
    assert "Version1 returned 0; printed nothing" in message
    assert "Version2 returned 0; printed 'debug: 0\\n'" in message


def test_ignore_output_passes():
    same, _ = Testing.compare(quiet, chatty, max_examples=20, ignore_output=True)
    assert same


def test_same_printed_output_passes():
    def chatty_too(x: int) -> int:
        print("debug:", x)
        return x + 0

    same, _ = Testing.compare(chatty, chatty_too, max_examples=20)
    assert same


def test_stderr_difference_is_reported_separately():
    import sys

    def warns(x: int) -> int:
        print("warning", file=sys.stderr)
        return x

    same, message = Testing.compare(quiet, warns, max_examples=20)
    assert not same
    assert "Version1 returned 0; wrote nothing to stderr" in message
    assert "Version2 returned 0; wrote 'warning\\n' to stderr" in message
    assert "printed" not in message          # stdout was the same, so not mentioned


def test_long_output_is_shortened():
    def very_chatty(x: int) -> int:
        print("x" * 1000)
        return x

    _, message = Testing.compare(quiet, very_chatty, max_examples=5)
    assert "..." in message
    assert len(message) < 600


# ---------- --compare-messages ----------

def check_v1(x: int) -> int:
    if x < 0:
        raise ValueError("x must not be negative")
    return x


def check_v2(x: int) -> int:
    if x < 0:
        raise ValueError(f"bad x: {x}")
    return x


def test_exception_messages_ignored_by_default():
    same, _ = Testing.compare(check_v1, check_v2, max_examples=50)
    assert same


def test_compare_messages_catches_changed_message():
    same, message = Testing.compare(check_v1, check_v2, max_examples=50, compare_messages=True)
    assert not same
    assert "Smallest input found: (x=-1)" in message
    assert "Version1 raised ValueError: x must not be negative" in message
    assert "Version2 raised ValueError: bad x: -1" in message


def test_compare_messages_still_passes_when_messages_match():
    def check_v3(x: int) -> int:
        if x < 0:
            raise ValueError("x must not be negative")
        return x + 0

    same, _ = Testing.compare(check_v1, check_v3, max_examples=50, compare_messages=True)
    assert same


# ---------- --float-tol ----------

def test_float_tolerance_in_same_value():
    assert not Testing.same_value(0.1 + 0.2, 0.3)
    assert Testing.same_value(0.1 + 0.2, 0.3, float_tol=1e-9)
    assert not Testing.same_value(0.1, 0.2, float_tol=1e-9)
    assert Testing.same_value(1, 1.0 + 1e-12, float_tol=1e-9)        # int vs float
    assert Testing.same_value(1e20, 1e20 + 1e6, float_tol=1e-9)      # relative
    assert Testing.same_value([0.3, {"k": (0.3,)}], [0.1 + 0.2, {"k": (0.1 + 0.2,)}],
                              float_tol=1e-9)
    assert not Testing.same_value([0.3], [0.3, 0.3], float_tol=1e-9)
    assert not Testing.same_value(float("inf"), float("-inf"), float_tol=1e-9)
    assert not Testing.same_value(True, 1.0 + 1e-12, float_tol=1e-9)  # bools aren't numbers here


def test_nan_inside_containers_counts_as_equal():
    nan = float("nan")
    assert Testing.same_value([nan, {"a": nan}], [float("nan"), {"a": float("nan")}])


def tenths_each(xs: list[int]) -> float:
    return sum((x % 1000) * 0.1 for x in xs)


def tenths_total(xs: list[int]) -> float:
    return sum(x % 1000 for x in xs) * 0.1      # same maths, different rounding


def test_float_rounding_difference_fails_without_tolerance():
    same, message = Testing.compare(tenths_each, tenths_total, max_examples=300)
    assert not same
    v1, v2 = message.splitlines()[1:]
    r1, r2 = float(v1.split()[-1]), float(v2.split()[-1])
    assert r1 != r2 and math.isclose(r1, r2, rel_tol=1e-9)    # only rounding differs


def test_float_rounding_difference_passes_with_tolerance():
    same, _ = Testing.compare(tenths_each, tenths_total, max_examples=300, float_tol=1e-9)
    assert same
