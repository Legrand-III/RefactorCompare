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

from hypothesis import HealthCheck, given, settings, strategies as st

from runner import UnusableHint, as_runner, decode_hint


class StrategyError(RuntimeError):
    pass


def parse_type(text):
    """Turn a type written by the user ("int", "list[str]", "Optional[float]") into a type."""
    namespace = {name: getattr(typing, name) for name in typing.__all__}
    namespace.update(__builtins__ if isinstance(__builtins__, dict) else vars(__builtins__))
    try:
        return eval(text, {"__builtins__": {}}, namespace)
    except Exception as exc:
        raise StrategyError(f"could not understand type {text!r}: {exc}") from None


def build_strategies(parameters, arg_types=None, ask=None):
    """Work out a Hypothesis strategy for every parameter.

    `parameters` comes from runner.describe_parameters. Types come from, in
    order: `arg_types` (user overrides), the function's type hints, or
    `ask(param_name)` if given. Parameters that have a default value and no
    known type are left out, so the default gets used.

    Returns (positional_names, positional_strategies, keyword_strategies).
    """
    arg_types = dict(arg_types or {})
    pos_names, pos_strats, kw_strats = [], [], {}
    missing, unusable = [], []
    for param in parameters:
        name = param["name"]
        if param["kind"] == "var":
            continue
        hint = decode_hint(param["hint"])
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
    if arg_types:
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


def with_message(result):
    """The outcome, with the exception message added to the exception name."""
    kind, value = result.outcome
    if kind == "raised" and result.message:
        return (kind, f"{value}: {result.message}")
    return result.outcome


def describe_inputs_after(pos_names, args, kwargs, after):
    """E.g. "left its arguments as xs=[3, 1, 2] (unchanged)"."""
    if after is None:
        return ""
    new_args, new_kwargs = after
    shown = []
    for name, old, new in zip(pos_names, args, new_args):
        shown.append((name, old, new))
    for name, old in kwargs.items():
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
    return f"returned {value!r}"


def compare(version1, version2, arg_types=None, ask=None, max_examples=500,
            ignore_output=False, compare_messages=False, float_tol=None):
    """Return (equivalent: bool, message: str).

    Versions are equivalent when they return the same values (or raise the
    same exceptions) and print the same output to stdout and stderr. If they
    also leave their arguments in a different state, they still count as
    equivalent, and the message gets a second part starting with "Note:"
    that shows an example.

    ignore_output:    don't compare what the versions print.
    compare_messages: exceptions must also have the same message.
    float_tol:        floats within this tolerance count as equal.

    Each version is a runner.VersionRunner (the function runs in its own
    process) or a plain function, which is called directly in this process.
    """
    run1, run2 = as_runner(version1), as_runner(version2)
    pos_names, pos_strats, kw_strats = build_strategies(run1.parameters, arg_types, ask)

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

    @settings(
        max_examples=max_examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(args=st.tuples(*pos_strats), kwargs=st.fixed_dictionaries(kw_strats))
    def versions_agree(args, kwargs):
        r1, r2 = run1(args, kwargs), run2(args, kwargs)
        o1, o2 = r1.outcome, r2.outcome
        if compare_messages:
            o1, o2 = with_message(r1), with_message(r2)
        shown = [f"{n}={v!r}" for n, v in zip(pos_names, args)]
        shown += [f"{n}={v!r}" for n, v in kwargs.items()]
        shown = ", ".join(shown)

        outcome_differs = not same_outcome(o1, o2, float_tol)
        output_differs = not ignore_output and not same_printed_output(r1, r2)
        inputs_differ = not same_inputs_after(r1.after, r2.after, float_tol)
        if inputs_differ:
            a1 = describe_inputs_after(pos_names, args, kwargs, r1.after)
            a2 = describe_inputs_after(pos_names, args, kwargs, r2.after)

        if outcome_differs or output_differs:
            d1, d2 = [describe(o1)], [describe(o2)]
            if output_differs:
                d1.append(describe_printed_output(r1, r2))
                d2.append(describe_printed_output(r2, r1))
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
        return False, str(exc)

    message = f"{max_examples} generated inputs gave the same result in both versions."
    if changed_inputs:
        _, shown, a1, a2 = min(changed_inputs)
        message += (
            "\nNote: the parameters were changed differently, but the code still"
            f" produces the same output. Example input: ({shown})\n"
            f"  Version1 {a1}\n"
            f"  Version2 {a2}"
        )
    return True, message
