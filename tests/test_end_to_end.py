"""Run the whole tool (Main.main) against throwaway repos and check the verdict.

Exit codes: 0 = same behaviour, 1 = difference found, 2 = error.
"""

import Main

FAST = ["--examples", "50"]


def run(repo, file, function, *extra):
    return Main.main([str(repo), "v1", "v2", file, function, *FAST, *extra])


# ---------- refactors that should PASS ----------

def test_equivalent_refactor_passes(make_repo, capsys):
    repo = make_repo(
        {"calc.py": """
            def total(items: list[int]) -> int:
                t = 0
                for x in items:
                    t += x
                return t
        """},
        {"calc.py": """
            def total(items: list[int]) -> int:
                return sum(items)
        """},
    )
    assert run(repo, "calc.py", "total") == 0
    assert "PASS" in capsys.readouterr().out


def test_same_exception_type_counts_as_equivalent(make_repo):
    repo = make_repo(
        {"calc.py": "def div(a: int, b: int) -> float:\n    return a / b\n"},
        {"calc.py": "def div(a: int, b: int) -> float:\n    result = a / b\n    return result\n"},
    )
    assert run(repo, "calc.py", "div") == 0


def test_untyped_function_with_arg_types(make_repo):
    repo = make_repo(
        {"calc.py": "def add(a, b):\n    return a + b\n"},
        {"calc.py": "def add(a, b):\n    ans = a + b\n    return ans\n"},
    )
    assert run(repo, "calc.py", "add", "--arg", "a=int", "--arg", "b=int") == 0


def test_keyword_only_and_default_parameters(make_repo):
    repo = make_repo(
        {"calc.py": "def scale(xs: list[int], *, by: int = 1) -> list[int]:\n"
                    "    return [x * by for x in xs]\n"},
        {"calc.py": "def scale(xs: list[int], *, by: int = 1) -> list[int]:\n"
                    "    out = []\n    for x in xs:\n        out.append(x * by)\n    return out\n"},
    )
    assert run(repo, "calc.py", "scale") == 0


def test_file_in_subfolder_and_dotted_name(make_repo):
    repo = make_repo(
        {"src/shapes.py": "class Sq:\n    @staticmethod\n    def area(s: int) -> int:\n        return s * s\n"},
        {"src/shapes.py": "class Sq:\n    @staticmethod\n    def area(s: int) -> int:\n        return s ** 2\n"},
    )
    assert run(repo, "src/shapes.py", "Sq.area") == 0


# ---------- refactors that should FAIL ----------

def test_behaviour_change_is_caught_with_smallest_input(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def div(a: int, b: int) -> float:\n    return a / b\n"},
        {"calc.py": "def div(a: int, b: int) -> float:\n    return a / b if b else 0.0\n"},
    )
    assert run(repo, "calc.py", "div") == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "a=0, b=0" in out                      # Hypothesis shrank to the simplest case
    assert "raised ZeroDivisionError" in out
    assert "returned 0.0" in out


def test_wrong_return_value_is_caught(make_repo):
    repo = make_repo(
        {"calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        {"calc.py": "def add(a: int, b: int) -> int:\n    return b\n"},
    )
    assert run(repo, "calc.py", "add") == 1


def test_change_in_same_named_helper_module_is_caught(make_repo):
    """Both versions import `helpers`; only helpers.py changes.

    If the two versions shared one cached copy of `helpers`, this would
    wrongly pass. Guards the isolation in loader.py.
    """
    main_file = "from helpers import clean\n\ndef tidy(s: str) -> str:\n    return clean(s)\n"
    repo = make_repo(
        {"pkg/text.py": main_file, "pkg/helpers.py": "def clean(s):\n    return s.strip()\n"},
        {"pkg/helpers.py": "def clean(s):\n    return s.strip() + '!'\n"},
    )
    assert run(repo, "pkg/text.py", "tidy") == 1


# ---------- errors (exit code 2) ----------

def test_missing_function(make_repo, capsys):
    repo = make_repo({"calc.py": "def f(x: int): return x\n"}, {})
    assert run(repo, "calc.py", "nope") == 2
    assert "nope not found" in capsys.readouterr().err


def test_missing_file(make_repo, capsys):
    repo = make_repo({"calc.py": "def f(x: int): return x\n"}, {})
    assert run(repo, "other.py", "f") == 2
    assert "does not exist" in capsys.readouterr().err


def test_bad_commit(make_repo, capsys):
    repo = make_repo({"calc.py": "def f(x: int): return x\n"}, {})
    assert Main.main([str(repo), "v1", "no-such-commit", "calc.py", "f"]) == 2
    assert "invalid reference" in capsys.readouterr().err


def test_untyped_parameter_without_arg_is_an_error(make_repo, capsys):
    # pytest's stdin is not a terminal, so the tool can't ask and must error out.
    repo = make_repo({"calc.py": "def add(a, b):\n    return a + b\n"}, {})
    assert run(repo, "calc.py", "add") == 2
    assert "--arg a=int" in capsys.readouterr().err


def test_file_that_fails_to_import(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def f(x: int): return x\n"},
        {"calc.py": "def f(x: int) return x\n"},     # syntax error in version 2
    )
    assert run(repo, "calc.py", "f") == 2
    assert "Version2 failed" in capsys.readouterr().err


# ---------- each version runs in its own process ----------

def test_infinite_loop_is_caught_instead_of_hanging(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def absval(x: int) -> int:\n    return abs(x)\n"},
        {"calc.py": "def absval(x: int) -> int:\n"
                    "    while x < 0:\n        pass\n    return x\n"},
    )
    assert run(repo, "calc.py", "absval", "--timeout", "0.5") == 1
    out = capsys.readouterr().out
    assert "x=-1" in out
    assert "Version2 did not finish within 0.5s" in out


def test_sys_exit_is_reported_not_fatal(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def check(x: int) -> int:\n"
                    "    if x < 0:\n        raise ValueError\n    return x\n"},
        {"calc.py": "import sys\n\ndef check(x: int) -> int:\n"
                    "    if x < 0:\n        sys.exit(1)\n    return x\n"},
    )
    assert run(repo, "calc.py", "check") == 1
    out = capsys.readouterr().out
    assert "Version1 raised ValueError" in out
    assert "Version2 called sys.exit(1)" in out


def test_change_in_helper_imported_inside_function_is_caught(make_repo):
    """The helper is imported when the function runs, not when the file loads."""
    main_file = "def tidy(s: str) -> str:\n    from helpers import clean\n    return clean(s)\n"
    repo = make_repo(
        {"pkg/text.py": main_file, "pkg/helpers.py": "def clean(s):\n    return s.strip()\n"},
        {"pkg/helpers.py": "def clean(s):\n    return s.strip() + '!'\n"},
    )
    assert run(repo, "pkg/text.py", "tidy") == 1


def test_global_state_is_not_shared_between_versions(make_repo):
    """Both versions count their calls on a shared library module. In one
    process they'd bump the same counter and seem to disagree."""
    code = ("def count(x: int) -> int:\n    import json\n"
            "    json.calls = getattr(json, 'calls', 0) + 1\n    return json.calls\n")
    repo = make_repo({"calc.py": code}, {"calc.py": code + "\n# refactored\n"})
    assert run(repo, "calc.py", "count") == 0


def test_type_hint_of_user_class_needs_arg(make_repo, capsys):
    code = "class Box:\n    pass\n\ndef f(b: Box) -> int:\n    return 1\n"
    repo = make_repo({"calc.py": code}, {})
    assert run(repo, "calc.py", "f") == 2
    assert "--arg b=int" in capsys.readouterr().err


def test_change_to_input_mutation_passes_with_a_note(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def biggest(xs: list[int]) -> int:\n"
                    "    return max(xs, default=0)\n"},
        {"calc.py": "def biggest(xs: list[int]) -> int:\n"
                    "    xs.sort()\n    return xs[-1] if xs else 0\n"},
    )
    assert run(repo, "calc.py", "biggest") == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "Note: the parameters were changed differently" in out
    assert "(unchanged)" in out and "(changed)" in out



# ---------- printed output, exception messages, float tolerance ----------

def test_added_print_fails_unless_ignore_output(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def double(x: int) -> int:\n    return x * 2\n"},
        {"calc.py": "def double(x: int) -> int:\n    print('doubling', x)\n    return x + x\n"},
    )
    assert run(repo, "calc.py", "double") == 1
    out = capsys.readouterr().out
    assert "Version1 returned 0; printed nothing" in out
    assert "Version2 returned 0; printed 'doubling 0\\n'" in out
    # The tool's own output isn't swallowed by the capturing.
    assert "Comparing calc.py:double" in out

    assert run(repo, "calc.py", "double", "--ignore-output") == 0


def test_compare_messages_flag(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def root(x: int) -> float:\n"
                    "    if x < 0:\n        raise ValueError('negative')\n    return x ** 0.5\n"},
        {"calc.py": "def root(x: int) -> float:\n"
                    "    if x < 0:\n        raise ValueError(f'{x} is negative')\n    return x ** 0.5\n"},
    )
    assert run(repo, "calc.py", "root") == 0
    assert run(repo, "calc.py", "root", "--compare-messages") == 1
    out = capsys.readouterr().out
    assert "Version1 raised ValueError: negative" in out
    assert "Version2 raised ValueError: -1 is negative" in out


def test_float_tol_flag(make_repo, capsys):
    repo = make_repo(
        {"calc.py": "def tenths(xs: list[int]) -> float:\n"
                    "    return sum((x % 1000) * 0.1 for x in xs)\n"},
        {"calc.py": "def tenths(xs: list[int]) -> float:\n"
                    "    return sum(x % 1000 for x in xs) * 0.1\n"},
    )
    assert run(repo, "calc.py", "tenths", "--examples", "300") == 1
    assert run(repo, "calc.py", "tenths", "--examples", "300", "--float-tol", "1e-9") == 0


def test_negative_float_tol_is_rejected(make_repo, capsys):
    import pytest
    repo = make_repo({"calc.py": "def f(x: int): return x\n"}, {})
    with pytest.raises(SystemExit):
        run(repo, "calc.py", "f", "--float-tol", "-1")
    assert "--float-tol must be 0 or more" in capsys.readouterr().err
