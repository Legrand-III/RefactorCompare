"""Property test that two versions of a function behave the same.

Hypothesis generates inputs from the function's parameter types, calls both
versions with the same inputs, and checks they give the same result (or both
raise the same kind of exception) and print the same output. Optionally,
exception messages are compared too, and floats only need to be within a
tolerance. It also checks whether they leave their arguments in the same
state; if only that differs (e.g. one version sorts a list in place, the
other doesn't), the result is still a pass, with a note showing an example.
Calls go through runner.py, which runs each version in its own process. On a
mismatch Hypothesis shrinks the input to the simplest one it can find that
still shows the difference.
"""

import math
import typing

from hypothesis import HealthCheck, given, reject, settings, strategies as st
from hypothesis.errors import FailedHealthCheck, Unsatisfiable

from recipes import ObjectSnapshot, UnusableHint
from runner import as_runner
from usertypes import StrategyError, UserTypes


def parse_type(text):
    """Turn a type written by the user ("int", "list[str]", "Optional[float]") into a type."""
    namespace = {name: getattr(typing, name) for name in typing.__all__}
    namespace.update(__builtins__ if isinstance(__builtins__, dict) else vars(__builtins__))
    try:
        return eval(text, {"__builtins__": {}}, namespace)
    except Exception as exc:
        raise StrategyError(f"could not understand type {text!r}: {exc}") from None


def build_strategies(parameters, arg_types=None, ask=None, user_types=None, strict=True):
    """Work out a Hypothesis strategy for every parameter.

    `parameters` comes from recipes.describe_signature. Types come from, in
    order: `arg_types` (user overrides), the function's type hints, or
    `ask(param_name)` if given. Parameters that have a default value and no
    known type are left out, so the default gets used. `user_types` turns
    hints that mention the user's own classes into stand-ins. With
    strict=False, `arg_types` entries for parameters the function doesn't
    have are ignored instead of being an error (used by --all).

    Returns (positional_names, positional_strategies, keyword_strategies).
    """
    user_types = user_types or UserTypes()
    arg_types = dict(arg_types or {})
    pos_names, pos_strats, kw_strats = [], [], {}
    missing, unusable = [], []
    for param in parameters:
        name = param["name"]
        if param["kind"] == "var":
            continue
        hint = user_types.hint(param["hint"])
        if name in arg_types:
            tp = arg_types.pop(name)
        elif isinstance(hint, UnusableHint):
            unusable.append(f"{name} ({hint})")
            continue
        elif hint is not None:
            tp = hint
        elif param["has_default"]:
            continue
        elif ask is not None:
            tp = ask(name)
        else:
            missing.append(name)
            continue

        strategy = st.from_type(tp)
        if param["kind"] == "positional":
            pos_names.append(name)
            pos_strats.append(strategy)
        else:
            kw_strats[name] = strategy

    if missing:
        raise StrategyError(
            "no type known for parameter(s) " + ", ".join(missing)
            + ". Add type hints or pass e.g. --arg " + missing[0] + "=int"
        )
    if unusable:
        raise StrategyError(
            "can't generate inputs from the type hint of " + ", ".join(unusable)
            + ". Pass a built-in type instead, e.g. --arg " + unusable[0].split()[0] + "=int"
        )
    if arg_types and strict:
        raise StrategyError("--arg given for unknown parameter(s): " + ", ".join(arg_types))
    return pos_names, pos_strats, kw_strats


def _is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def same_value(a, b, float_tol=None):
    """Compare two values, looking inside lists, tuples and dicts.

    NaN counts as equal to NaN. With `float_tol`, two numbers (at least one
    of them a float) count as equal when they are within float_tol of each
    other, either absolutely or relative to their size.
    """
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if float_tol is not None and _is_number(a) and _is_number(b) \
            and (isinstance(a, float) or isinstance(b, float)):
        return math.isclose(a, b, rel_tol=float_tol, abs_tol=float_tol)
    if type(a) is type(b) and isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same_value(x, y, float_tol) for x, y in zip(a, b))
    if type(a) is type(b) and isinstance(a, dict):
        return a.keys() == b.keys() and all(same_value(a[k], b[k], float_tol) for k in a)
    if isinstance(a, ObjectSnapshot) and isinstance(b, ObjectSnapshot) \
            and a.state is not None and b.state is not None:
        return a.qualname == b.qualname and same_value(a.state, b.state, float_tol)
    try:
        return bool(a == b)
    except Exception:
        return repr(a) == repr(b)


def same_outcome(o1, o2, float_tol=None):
    return o1[0] == o2[0] and same_value(o1[1], o2[1], float_tol)


def same_inputs_after(after1, after2, float_tol=None):
    """Did both versions leave their arguments in the same state?

    `after` is None when a call timed out or crashed; there is nothing to
    compare then.
    """
    if after1 is None or after2 is None:
        return True
    return same_value(after1, after2, float_tol) or repr(after1) == repr(after2)


def same_printed_output(r1, r2):
    """Did both calls print the same? Not checked if either timed out or crashed."""
    if r1.stdout is None or r2.stdout is None:
        return True
    return (r1.stdout, r1.stderr) == (r2.stdout, r2.stderr)


def _shorten(text, limit=200):
    text = repr(text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def describe_printed_output(r, other):
    """Describe r's printed output, mentioning only streams that differ from other's."""
    parts = []
    if r.stdout != other.stdout:
        parts.append(f"printed {_shorten(r.stdout)}" if r.stdout else "printed nothing")
    if r.stderr != other.stderr:
        parts.append(f"wrote {_shorten(r.stderr)} to stderr" if r.stderr
                     else "wrote nothing to stderr")
    return "; ".join(parts)


def same_files(r1, r2):
    """Did both calls leave the same files in their folders? Not checked for
    calls without a folder (timed out, crashed, or run in this process)."""
    if r1.files is None or r2.files is None:
        return True
    if r1.files.keys() != r2.files.keys():
        return False
    return all(_file_key(r1.files[p]) == _file_key(r2.files[p]) for p in r1.files)


def _file_key(info):
    return None if info is None else info["digest"]


def _show_file(path, info):
    if info is None:
        return path
    if info["text"] is not None:
        return f"{path} = {_shorten(info['text'])}"
    return f"{path} = <{info['size']} bytes>"


def describe_files(r, other):
    """Describe r's files, mentioning only those that differ from other's."""
    parts = []
    for path in sorted(set(r.files) | set(other.files)):
        mine, theirs = r.files.get(path, "missing"), other.files.get(path, "missing")
        if mine == "missing":
            parts.append(f"did not create {path}")
        elif theirs == "missing":
            parts.append(f"created {_show_file(path, mine)}")
        elif _file_key(mine) != _file_key(theirs):
            parts.append(f"wrote {_show_file(path, mine)}")
    return "; ".join(parts)


def describe_unchecked(unchecked):
    """The "Not checked" section, from {"Version1": [notes], "Version2": [notes]}."""
    def listing(notes, limit=5):
        shown = "; ".join(notes[:limit])
        return shown + (f"; and {len(notes) - limit} more" if len(notes) > limit else "")

    notes1, notes2 = unchecked["Version1"], unchecked["Version2"]
    if not notes1 and not notes2:
        return ""
    lines = ["Not checked: these side effects happen outside the function's own "
             "folder, so they were not compared:"]
    if notes1 == notes2:
        lines.append(f"  Both versions: {listing(notes1)}")
    else:
        lines.append(f"  Version1: {listing(notes1) or 'nothing'}")
        lines.append(f"  Version2: {listing(notes2) or 'nothing'}")
    return "\n".join(lines)


def with_message(result):
    """The outcome, with the exception message added to the exception name."""
    kind, value = result.outcome
    if kind == "raised" and result.message:
        return (kind, f"{value}: {result.message}")
    return result.outcome


def describe_inputs_after(pos_names, result):
    """E.g. "left its arguments as xs=[3, 1, 2] (unchanged)"."""
    if result.after is None or result.before is None:
        return ""
    (old_args, old_kwargs), (new_args, new_kwargs) = result.before, result.after
    shown = []
    for name, old, new in zip(pos_names, old_args, new_args):
        shown.append((name, old, new))
    for name, old in old_kwargs.items():
        shown.append((name, old, new_kwargs.get(name)))
    parts = []
    for name, old, new in shown:
        state = "unchanged" if same_value(old, new) or repr(old) == repr(new) else "changed"
        parts.append(f"{name}={new!r} ({state})")
    return "left its arguments as " + ", ".join(parts)


def describe(outcome):
    kind, value = outcome
    if kind == "raised":
        return f"raised {getattr(value, '__name__', value)}"
    if kind == "exited":
        return f"called sys.exit({value!r})"
    if kind == "timed out":
        return f"did not finish within {value:g}s (infinite loop?)"
    if kind == "crashed":
        return f"crashed its process (exit code {value})"
    if kind == "build failed":
        return f"could not build its input: {value}"
    return f"returned {value!r}"


def compare(version1, version2, arg_types=None, ask=None, max_examples=500,
            ignore_output=False, compare_messages=False, float_tol=None,
            user_types=None, strict_args=True, ignore_files=False):
    """Return (equivalent: bool, message: str).

    Versions are equivalent when they return the same values (or raise the
    same exceptions), print the same output to stdout and stderr, and leave
    the same files in their folders. If they also leave their arguments in a
    different state, they still count as equivalent, and the message gets a
    part starting with "Note:" that shows an example. Side effects outside
    the folders (network, databases, other programs, other files) are listed
    in a part starting with "Not checked:".

    For a pass, the message's first line is the summary and any further
    parts follow, separated by blank lines.

    ignore_output:    don't compare what the versions print.
    ignore_files:     don't compare the files the versions leave.
    compare_messages: exceptions must also have the same message.
    float_tol:        floats within this tolerance count as equal.
    user_types:       usertypes.UserTypes for generating the user's own
                      classes; by default one is made that asks version1.
    strict_args:      False to ignore arg_types for parameters this
                      function doesn't have.

    Each version is a runner.VersionRunner (the function runs in its own
    process) or a plain function, which is called directly in this process.
    """
    run1, run2 = as_runner(version1), as_runner(version2)
    if user_types is None:
        user_types = UserTypes(getattr(run1, "describe_class", None))
    pos_names, pos_strats, kw_strats = build_strategies(
        run1.parameters, arg_types, ask, user_types, strict_args)

    sig2_names = [p["name"] for p in run2.parameters]
    if pos_names and sig2_names[: len(pos_names)] != pos_names:
        print(f"Note: parameter names differ: {pos_names} vs {sig2_names}. "
              "Arguments are passed by position.")

    print("Generating inputs:")
    for name, strategy in zip(pos_names, pos_strats):
        print(f"  {name}: {strategy}")
    for name, strategy in kw_strats.items():
        print(f"  {name}: {strategy}")

    # Inputs where the results matched but the arguments were left in a
    # different state. Not a failure; the simplest one is shown as a note.
    changed_inputs = []
    # Why the last input was skipped because neither version could build it.
    build_errors = []
    # Side effects outside the folders, over all calls, for the report.
    unchecked = {"Version1": [], "Version2": []}

    def collect_unchecked(tag, result):
        for note in result.unchecked or ():
            if note not in unchecked[tag]:
                unchecked[tag].append(note)

    @settings(
        max_examples=max_examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(args=st.tuples(*pos_strats), kwargs=st.fixed_dictionaries(kw_strats))
    def versions_agree(args, kwargs):
        r1, r2 = run1(args, kwargs), run2(args, kwargs)
        collect_unchecked("Version1", r1)
        collect_unchecked("Version2", r2)
        o1, o2 = r1.outcome, r2.outcome
        if o1[0] == o2[0] == "build failed":
            # e.g. the constructor rejected the generated values: not a usable input.
            build_errors[:] = [o1[1]]
            reject()
        if compare_messages:
            o1, o2 = with_message(r1), with_message(r2)
        shown = [f"{n}={v!r}" for n, v in zip(pos_names, args)]
        shown += [f"{n}={v!r}" for n, v in kwargs.items()]
        shown = ", ".join(shown)

        outcome_differs = not same_outcome(o1, o2, float_tol)
        output_differs = not ignore_output and not same_printed_output(r1, r2)
        files_differ = not ignore_files and not same_files(r1, r2)
        inputs_differ = not same_inputs_after(r1.after, r2.after, float_tol)
        if inputs_differ:
            a1 = describe_inputs_after(pos_names, r1)
            a2 = describe_inputs_after(pos_names, r2)

        if outcome_differs or output_differs or files_differ:
            d1, d2 = [describe(o1)], [describe(o2)]
            if output_differs:
                d1.append(describe_printed_output(r1, r2))
                d2.append(describe_printed_output(r2, r1))
            if files_differ:
                d1.append(describe_files(r1, r2))
                d2.append(describe_files(r2, r1))
            if inputs_differ:
                d1.append(a1)
                d2.append(a2)
            raise AssertionError(
                f"Smallest input found: ({shown})\n"
                f"  Version1 {'; '.join(d1)}\n"
                f"  Version2 {'; '.join(d2)}"
            )
        if inputs_differ:
            changed_inputs.append((len(shown), shown, a1, a2))

    try:
        versions_agree()
    except AssertionError as exc:
        not_checked = describe_unchecked(unchecked)
        return False, str(exc) + (f"\n\n{not_checked}" if not_checked else "")
    except (Unsatisfiable, FailedHealthCheck) as exc:
        if not build_errors:
            raise
        raise StrategyError(
            f"most generated inputs could not be built, e.g. {build_errors[0]}. "
            "Register a strategy that makes valid objects in a --strategies file"
        ) from None

    parts = [f"{max_examples} generated inputs gave the same result in both versions."]
    if changed_inputs:
        _, shown, a1, a2 = min(changed_inputs)
        parts.append(
            "Note: the parameters were changed differently, but the code still"
            f" produces the same output. Example input: ({shown})\n"
            f"  Version1 {a1}\n"
            f"  Version2 {a2}"
        )
    not_checked = describe_unchecked(unchecked)
    if not_checked:
        parts.append(not_checked)
    return True, "\n\n".join(parts)
