"""Property test that two versions of a function behave the same.

Hypothesis generates inputs from the function's parameter types, calls both
versions with the same inputs, and checks they give the same result (or both
raise the same kind of exception). It also checks whether they leave their
arguments in the same state; if only that differs (e.g. one version sorts
a list in place, the other doesn't), the result is still a pass, with a note
showing an example. Calls go through runner.py, which runs
each version in its own process. On a mismatch Hypothesis shrinks the input
to the simplest one it can find that still shows the difference.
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


def same_value(a, b):
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    try:
        return bool(a == b)
    except Exception:
        return repr(a) == repr(b)


def same_outcome(o1, o2):
    return o1[0] == o2[0] and same_value(o1[1], o2[1])


def same_inputs_after(after1, after2):
    """Did both versions leave their arguments in the same state?

    `after` is None when a call timed out or crashed; there is nothing to
    compare then. repr is the fallback so e.g. [nan] counts as equal to [nan].
    """
    if after1 is None or after2 is None:
        return True
    return same_value(after1, after2) or repr(after1) == repr(after2)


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
        state = "unchanged" if same_inputs_after(old, new) else "changed"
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


def compare(version1, version2, arg_types=None, ask=None, max_examples=500):
    """Return (equivalent: bool, message: str).

    Versions are equivalent when they return the same values (or raise the
    same exceptions). If they also leave their arguments in a different
    state, they still count as equivalent, and the message gets a second
    part starting with "Note:" that shows an example.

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
        o1, after1 = run1(args, kwargs)
        o2, after2 = run2(args, kwargs)
        shown = [f"{n}={v!r}" for n, v in zip(pos_names, args)]
        shown += [f"{n}={v!r}" for n, v in kwargs.items()]
        shown = ", ".join(shown)
        d1, d2 = describe(o1), describe(o2)
        inputs_differ = not same_inputs_after(after1, after2)
        if inputs_differ:
            a1 = describe_inputs_after(pos_names, args, kwargs, after1)
            a2 = describe_inputs_after(pos_names, args, kwargs, after2)

        if not same_outcome(o1, o2):
            if inputs_differ:
                d1, d2 = f"{d1}; {a1}", f"{d2}; {a2}"
            raise AssertionError(
                f"Smallest input found: ({shown})\n"
                f"  Version1 {d1}\n"
                f"  Version2 {d2}"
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
