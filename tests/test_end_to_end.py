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


def test_user_class_with_untyped_constructor_needs_strategies(make_repo, capsys):
    code = ("class Box:\n    def __init__(self, size):\n        self.size = size\n\n"
            "def f(b: Box) -> int:\n    return 1\n")
    repo = make_repo({"calc.py": code}, {})
    assert run(repo, "calc.py", "f") == 2
    err = capsys.readouterr().err
    assert "can't build Box: constructor parameter 'size' has no type hint" in err
    assert "--strategies" in err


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


# ---------- the code's own classes ----------

POINT = '''
from dataclasses import dataclass

@dataclass
class Point:
    x: int
    y: int
'''


def test_dataclass_argument_is_built_from_its_constructor(make_repo, capsys):
    repo = make_repo(
        {"shapes.py": POINT + "\ndef norm1(p: Point) -> int:\n    return abs(p.x) + abs(p.y)\n"},
        {"shapes.py": POINT + "\ndef norm1(p: Point) -> int:\n    return abs(p.x + p.y)\n"},
    )
    assert run(repo, "shapes.py", "norm1") == 1
    out = capsys.readouterr().out
    assert "p: builds(Point, integers(), integers())" in out
    assert "Smallest input found: (p=Point(" in out


def test_containers_and_optional_of_own_class(make_repo):
    body = ("from typing import Optional\n\n"
            "def total(ps: list[Point], extra: Optional[Point]) -> int:\n"
            "    t = sum(p.x for p in ps)\n"
            "    return t + (extra.x if extra else 0)\n")
    refactored = body.replace("    t = sum(p.x for p in ps)\n",
                              "    t = 0\n    for p in ps:\n        t += p.x\n")
    repo = make_repo({"shapes.py": POINT + body}, {"shapes.py": POINT + refactored})
    assert run(repo, "shapes.py", "total") == 0


def test_recursive_class(make_repo):
    node = ("from typing import Optional\n\n"
            "class Node:\n"
            "    def __init__(self, value: int, next: Optional['Node'] = None):\n"
            "        self.value, self.next = value, next\n\n")
    v1 = node + "def length(n: Node) -> int:\n    return 1 + (length(n.next) if n.next else 0)\n"
    v2 = node + ("def length(n: Node) -> int:\n    count = 0\n"
                 "    while n:\n        count += 1\n        n = n.next\n    return count\n")
    repo = make_repo({"linked.py": v1}, {"linked.py": v2})
    assert run(repo, "linked.py", "length") == 0


def test_enum_argument(make_repo, capsys):
    colors = "import enum\n\nclass Color(enum.Enum):\n    RED = 1\n    GREEN = 2\n    BLUE = 3\n\n"
    repo = make_repo(
        {"paint.py": colors + "def warm(c: Color) -> bool:\n    return c is Color.RED\n"},
        {"paint.py": colors + "def warm(c: Color) -> bool:\n    return c in (Color.RED, Color.GREEN)\n"},
    )
    assert run(repo, "paint.py", "warm") == 1
    assert "Smallest input found: (c=Color.GREEN)" in capsys.readouterr().out


def test_returned_objects_compared_by_attributes(make_repo, capsys):
    cls = ("class Pair:\n    def __init__(self, a, b):\n        self.a, self.b = a, b\n\n")
    repo = make_repo(
        {"pairs.py": cls + "def swap(a: int, b: int) -> Pair:\n    return Pair(b, a)\n"},
        {"pairs.py": cls + "def swap(a: int, b: int) -> Pair:\n"
                           "    return Pair(b, a) if a >= 0 else Pair(a, b)\n"},
    )
    assert run(repo, "pairs.py", "swap") == 1
    out = capsys.readouterr().out
    assert "Smallest input found: (a=-1, b=0)" in out
    assert "Version1 returned Pair(a=0, b=-1)" in out
    assert "Version2 returned Pair(a=-1, b=0)" in out


def test_returned_objects_with_same_attributes_pass(make_repo):
    cls = ("class Pair:\n    def __init__(self, a, b):\n        self.a, self.b = a, b\n\n")
    repo = make_repo(
        {"pairs.py": cls + "def swap(a: int, b: int) -> Pair:\n    return Pair(b, a)\n"},
        {"pairs.py": cls + "def swap(a: int, b: int) -> Pair:\n    p = Pair(a, b)\n"
                           "    p.a, p.b = p.b, p.a\n    return p\n"},
    )
    assert run(repo, "pairs.py", "swap") == 0


# ---------- instance methods ----------

COUNTER = '''
class Counter:
    def __init__(self, start: int):
        self.count = start

    def add(self, n: int) -> int:
{body}
'''


def test_instance_method_builds_self(make_repo, capsys):
    repo = make_repo(
        {"counter.py": COUNTER.format(body="        self.count += n\n        return self.count")},
        {"counter.py": COUNTER.format(body="        self.count = self.count + n\n        return self.count")},
    )
    assert run(repo, "counter.py", "Counter.add") == 0
    assert "self: builds(Counter, integers())" in capsys.readouterr().out


def test_instance_method_bug_is_caught(make_repo, capsys):
    repo = make_repo(
        {"counter.py": COUNTER.format(body="        self.count += n\n        return self.count")},
        {"counter.py": COUNTER.format(body="        self.count += abs(n)\n        return self.count")},
    )
    assert run(repo, "counter.py", "Counter.add") == 1
    out = capsys.readouterr().out
    assert "Smallest input found: (self=Counter(0), n=-1)" in out
    assert "left its arguments as self=Counter(count=-1) (changed)" in out


def test_instance_method_that_forgets_to_update_self_gets_a_note(make_repo, capsys):
    repo = make_repo(
        {"counter.py": COUNTER.format(body="        self.count += n\n        return self.count")},
        {"counter.py": COUNTER.format(body="        return self.count + n")},
    )
    assert run(repo, "counter.py", "Counter.add") == 0
    out = capsys.readouterr().out
    assert "Note: the parameters were changed differently" in out


# ---------- --strategies ----------

STRICT_POINT = '''
class Point:
    def __init__(self, x: int, y: int):
        if not (0 <= x < 10 and 0 <= y < 10):
            raise ValueError("off the board")
        self.x, self.y = x, y

def on_diagonal(p: Point) -> bool:
{body}
'''


def strict_point_repo(make_repo):
    return make_repo(
        {"board.py": STRICT_POINT.format(body="    return p.x == p.y")},
        {"board.py": STRICT_POINT.format(body="    return p.x - p.y == 0 and p.x != 9")},
    )


def test_constructor_rejecting_most_inputs_suggests_strategies(make_repo, capsys):
    assert run(strict_point_repo(make_repo), "board.py", "on_diagonal") == 2
    err = capsys.readouterr().err
    assert "most generated inputs could not be built" in err
    assert "Point(" in err and "ValueError: off the board" in err
    assert "--strategies" in err


def test_strategies_file(make_repo, tmp_path, capsys):
    strategies = tmp_path / "my_strats.py"
    strategies.write_text(
        "from hypothesis import strategies as st\n"
        "from board import Point\n"
        "st.register_type_strategy(Point, st.builds(Point, st.integers(0, 9), st.integers(0, 9)))\n"
    )
    repo = strict_point_repo(make_repo)
    assert run(repo, "board.py", "on_diagonal", "--strategies", str(strategies)) == 1
    out = capsys.readouterr().out
    assert "Smallest input found: (p=Point(9, 9))" in out


def test_strategies_file_with_unknown_class(make_repo, tmp_path, capsys):
    strategies = tmp_path / "my_strats.py"
    strategies.write_text("from board import Nope\n")
    assert run(strict_point_repo(make_repo), "board.py", "on_diagonal",
               "--strategies", str(strategies)) == 2
    err = capsys.readouterr().err
    assert "my_strats.py failed" in err and "Nope" in err


# ---------- --all ----------

def test_all_compares_every_shared_function(make_repo, capsys):
    v1 = ("def same(x: int) -> int:\n    return x * 2\n\n"
          "def differs(x: int) -> int:\n    return abs(x)\n\n"
          "def untyped(x):\n    return x\n\n"
          "def removed(x: int) -> int:\n    return x\n\n"
          "class Calc:\n    @staticmethod\n    def inc(x: int) -> int:\n        return x + 1\n")
    v2 = ("def same(x: int) -> int:\n    return x + x\n\n"
          "def differs(x: int) -> int:\n    return x\n\n"
          "def untyped(x):\n    return x\n\n"
          "def added(x: int) -> int:\n    return x\n\n"
          "class Calc:\n    @staticmethod\n    def inc(x: int) -> int:\n        return 1 + x\n")
    repo = make_repo({"calc.py": v1}, {"calc.py": v2})
    assert Main.main([str(repo), "v1", "v2", "calc.py", "--all", *FAST]) == 1
    out = capsys.readouterr().out
    summary = out.split("===========================")[-1]
    assert "PASS     same" in summary
    assert "FAIL     differs" in summary and "Smallest input found: (x=-1)" in summary
    assert "SKIPPED  untyped" in summary and "--arg x=int" in summary
    assert "PASS     Calc.inc" in summary
    assert "Only in Version1 (not compared): removed" in summary
    assert "Only in Version2 (not compared): added" in summary
    assert "2 passed, 1 failed, 1 skipped" in summary


def test_all_applies_arg_types_where_they_fit(make_repo, capsys):
    code = "def a(x):\n    return x\n\ndef b(y: str) -> str:\n    return y\n"
    repo = make_repo({"calc.py": code}, {"calc.py": code + "\n# refactored\n"})
    assert Main.main([str(repo), "v1", "v2", "calc.py", "--all", "--arg", "x=int", *FAST]) == 0
    assert "2 passed, 0 failed, 0 skipped" in capsys.readouterr().out


def test_all_with_nothing_comparable_is_an_error(make_repo, capsys):
    repo = make_repo({"calc.py": "def f(x):\n    return x\n"}, {})
    assert Main.main([str(repo), "v1", "v2", "calc.py", "--all", *FAST]) == 2


def test_all_and_function_together_is_rejected(make_repo, capsys):
    import pytest
    repo = make_repo({"calc.py": "def f(x: int): return x\n"}, {})
    with pytest.raises(SystemExit):
        Main.main([str(repo), "v1", "v2", "calc.py", "f", "--all"])
    assert "either a FUNCTION or --all" in capsys.readouterr().err


def test_file_named_like_a_standard_library_module(make_repo):
    """queue.py can't be imported as `queue` (that's the standard library's),
    so it gets another name; its own class must still work."""
    code = POINT + "\ndef first(p: Point) -> int:\n    return p.x\n"
    repo = make_repo({"queue.py": code}, {"queue.py": code + "\n# refactored\n"})
    assert run(repo, "queue.py", "first") == 0


def test_strategies_file_importing_from_a_package(make_repo, tmp_path):
    strategies = tmp_path / "pkg_strats.py"
    strategies.write_text(
        "from hypothesis import strategies as st\n"
        "from geo.board import Point\n"
        "st.register_type_strategy(Point, st.builds(Point, st.integers(0, 9), st.integers(0, 9)))\n"
    )
    v1 = STRICT_POINT.format(body="    return p.x == p.y")
    v2 = STRICT_POINT.format(body="    return p.x - p.y == 0")
    # The compared function takes a geo.board.Point, whose constructor rejects
    # most integers, so this only passes if the package import in the
    # strategies file reaches the same class.
    user = ("from geo.board import Point\n\n"
            "def check(p: Point) -> bool:\n    from geo.board import on_diagonal\n"
            "    return on_diagonal(p)\n")
    repo = make_repo(
        {"geo/__init__.py": "", "geo/board.py": v1, "use.py": user},
        {"geo/board.py": v2},
    )
    assert run(repo, "use.py", "check", "--strategies", str(strategies)) == 0


# ---------- side effects: files, network, databases ----------

def test_different_file_contents_are_caught(make_repo, capsys):
    v1 = ("def save(n: int) -> None:\n"
          "    with open('out.txt', 'w') as f:\n        f.write(str(n))\n")
    v2 = ("def save(n: int) -> None:\n"
          "    with open('out.txt', 'w') as f:\n        f.write(str(abs(n)))\n")
    repo = make_repo({"io_code.py": v1}, {"io_code.py": v2})
    assert run(repo, "io_code.py", "save") == 1
    out = capsys.readouterr().out
    assert "Smallest input found: (n=-1)" in out
    assert "Version1 returned None; wrote out.txt = '-1'" in out
    assert "Version2 returned None; wrote out.txt = '1'" in out


def test_file_created_by_only_one_version_is_caught(make_repo, capsys):
    v1 = "def log(n: int) -> int:\n    return n\n"
    v2 = ("import os\n\ndef log(n: int) -> int:\n"
          "    os.makedirs('logs', exist_ok=True)\n"
          "    with open('logs/calls.log', 'a') as f:\n        f.write('called\\n')\n"
          "    return n\n")
    repo = make_repo({"io_code.py": v1}, {"io_code.py": v2})
    assert run(repo, "io_code.py", "log") == 1
    out = capsys.readouterr().out
    assert "Version1 returned 0; did not create logs/calls.log" in out
    assert "Version2 returned 0; created logs/calls.log = 'called\\n'" in out
    assert run(repo, "io_code.py", "log", "--ignore-files") == 0


def test_each_call_starts_in_an_empty_folder(make_repo):
    """Appending to a file must not pile up across calls, or results would
    depend on which inputs Hypothesis happened to try before."""
    code = ("def count_lines(n: int) -> int:\n"
            "    with open('data.txt', 'a') as f:\n        f.write('x\\n')\n"
            "    with open('data.txt') as f:\n        return len(f.readlines())\n")
    repo = make_repo({"io_code.py": code}, {"io_code.py": code + "\n# refactored\n"})
    assert run(repo, "io_code.py", "count_lines") == 0


def test_same_files_pass(make_repo):
    v1 = ("def save(xs: list[int]) -> None:\n"
          "    with open('out.txt', 'w') as f:\n        f.write(','.join(map(str, xs)))\n")
    v2 = ("def save(xs: list[int]) -> None:\n"
          "    text = ''\n    for i, x in enumerate(xs):\n"
          "        text += (',' if i else '') + str(x)\n"
          "    with open('out.txt', 'w') as f:\n        f.write(text)\n")
    repo = make_repo({"io_code.py": v1}, {"io_code.py": v2})
    assert run(repo, "io_code.py", "save") == 0


def test_network_access_is_reported_not_checked(make_repo, capsys):
    code = ("import socket\n\ndef ping(n: int) -> int:\n"
            "    s = socket.socket()\n    s.settimeout(0.01)\n"
            "    try:\n        s.connect(('127.0.0.1', 9))\n"
            "    except OSError:\n        pass\n"
            "    finally:\n        s.close()\n    return n\n")
    repo = make_repo({"net.py": code}, {"net.py": code + "\n# refactored\n"})
    assert run(repo, "net.py", "ping") == 0
    out = capsys.readouterr().out
    assert "Not checked" in out
    assert "connected to 127.0.0.1:9" in out


def test_database_access_is_reported_not_checked(make_repo, capsys, tmp_path):
    db = tmp_path / "shop.db"
    code = (f"import sqlite3\n\ndef stock(n: int) -> int:\n"
            f"    con = sqlite3.connect({str(db)!r})\n    con.close()\n    return n\n")
    repo = make_repo({"db.py": code}, {"db.py": code + "\n# refactored\n"})
    assert run(repo, "db.py", "stock") == 0
    out = capsys.readouterr().out
    assert "Not checked" in out
    assert f"opened SQLite database {db}" in out


def test_writing_outside_its_folder_is_reported_not_checked(make_repo, capsys, tmp_path):
    target = tmp_path / "elsewhere.txt"
    code = (f"def save(n: int) -> None:\n"
            f"    with open({str(target)!r}, 'w') as f:\n        f.write(str(n))\n")
    repo = make_repo({"io_code.py": code}, {"io_code.py": code + "\n# refactored\n"})
    assert run(repo, "io_code.py", "save") == 0
    out = capsys.readouterr().out
    assert "Not checked" in out
    assert f"wrote to {target}" in out


def test_running_a_program_is_reported_not_checked(make_repo, capsys):
    code = ("import subprocess\n\ndef run_it(n: int) -> int:\n"
            "    subprocess.run(['true'])\n    return n\n")
    repo = make_repo({"proc.py": code}, {"proc.py": code + "\n# refactored\n"})
    assert run(repo, "proc.py", "run_it") == 0
    out = capsys.readouterr().out
    assert "Not checked" in out
    assert "ran a program: ['true']" in out


def test_no_side_effects_means_no_not_checked_section(make_repo, capsys):
    code = "def f(x: int) -> int:\n    return x\n"
    repo = make_repo({"calc.py": code}, {"calc.py": code + "\n# refactored\n"})
    assert run(repo, "calc.py", "f") == 0
    assert "Not checked" not in capsys.readouterr().out
