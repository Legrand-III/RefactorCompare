"""RefactorCompare: check whether a function behaves the same in two commits.

Usage:
    python Main.py REPO COMMIT1 COMMIT2 FILE FUNCTION [--arg NAME=TYPE ...]
    python Main.py REPO COMMIT1 COMMIT2 FILE --all

Example (this repo's own history, where add() has no type hints):
    python Main.py . a992c23 8afd8d5 Math.py add --arg num1=int --arg num2=int

Any argument left out is asked for interactively, and so is the type of any
parameter that has no type hint.

Each version is imported and run in its own process, so the versions can't
share modules or global state, sys.exit() and crashes are reported as
outcomes, and a call taking longer than --timeout seconds (default 2) is
stopped and reported as hanging.

What each version prints is compared too (turn off with --ignore-output).
--compare-messages also compares exception messages, and --float-tol TOL
lets floats differ by up to TOL.

FUNCTION can be "Class.method", including ordinary instance methods: `self`
is then built like any argument of that class. Arguments typed with the
code's own classes are built from the class's constructor, with each
constructor argument generated from its type hint. For classes that need
more care, pass --strategies FILE, a Python file such as:

    from hypothesis import strategies as st
    from shapes import Point
    st.register_type_strategy(Point, st.builds(Point, x=st.integers(0, 9)))

--all compares every function and method the two versions of FILE share.

Each version runs every call in its own empty working folder, and the files
a call leaves there are compared (turn off with --ignore-files). Side effects
elsewhere (network, databases, other programs, files outside that folder)
really happen and are listed as "not checked"; they are not compared.

Exit code: 0 = same behaviour, 1 = difference found, 2 = error.
With --all: 1 if any function differs, 2 if none could be compared.
"""

import argparse
import sys

import Testing
from checkout import GitError, checkout_versions
from loader import LoadError
from runner import VersionRunner
from usertypes import UserTypes, load_strategies_file


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Compare a function's behaviour between two git commits using Hypothesis."
    )
    parser.add_argument("repo", nargs="?", help="repository URL or local path")
    parser.add_argument("commit1", nargs="?", help="original commit / branch / tag")
    parser.add_argument("commit2", nargs="?", help="refactored commit / branch / tag")
    parser.add_argument("file", nargs="?", help="path to the .py file inside the repo")
    parser.add_argument("function", nargs="?", help="function name (Class.method also works)")
    parser.add_argument(
        "--all", action="store_true",
        help="compare every function the two versions of FILE share",
    )
    parser.add_argument(
        "--strategies", metavar="FILE",
        help="Python file registering Hypothesis strategies for your own classes",
    )
    parser.add_argument(
        "--arg", action="append", default=[], metavar="NAME=TYPE",
        help="type for a parameter, e.g. --arg x=int --arg items='list[str]'",
    )
    parser.add_argument("--examples", type=int, default=500, help="inputs to try (default 500)")
    parser.add_argument(
        "--timeout", type=float, default=2.0,
        help="seconds one call may take before it counts as hanging (default 2)",
    )
    parser.add_argument(
        "--ignore-output", action="store_true",
        help="don't compare what the versions print (e.g. added debug messages are fine)",
    )
    parser.add_argument(
        "--ignore-files", action="store_true",
        help="don't compare the files the versions create in their working folder",
    )
    parser.add_argument(
        "--compare-messages", action="store_true",
        help="exceptions must have the same message, not just the same type",
    )
    parser.add_argument(
        "--float-tol", type=float, default=None, metavar="TOL",
        help="count floats as equal when within TOL, e.g. --float-tol 1e-9",
    )
    parser.add_argument("--keep", action="store_true", help="keep the checked-out versions")
    args = parser.parse_args(argv)
    if args.float_tol is not None and args.float_tol < 0:
        parser.error("--float-tol must be 0 or more")
    if args.all and args.function:
        parser.error("give either a FUNCTION or --all, not both")

    prompts = {
        "repo": "Repo link or path: ",
        "commit1": "First (original) commit: ",
        "commit2": "Second (refactored) commit: ",
        "file": "Path to the file, relative to the repo root (e.g. src/Math.py): ",
        "function": "Function name: ",
    }
    if args.all:
        del prompts["function"]
    for field, prompt in prompts.items():
        if not getattr(args, field):
            setattr(args, field, input(prompt).strip())
    args.file = args.file.replace("\\", "/")

    arg_types = {}
    for item in args.arg:
        name, sep, type_text = item.partition("=")
        if not sep:
            parser.error(f"--arg must look like NAME=TYPE, got {item!r}")
        arg_types[name.strip()] = Testing.parse_type(type_text.strip())
    args.arg_types = arg_types
    return args


def ask_type(param_name):
    while True:
        text = input(f"Type of parameter '{param_name}' (e.g. int, str, list[int]): ").strip()
        try:
            return Testing.parse_type(text)
        except Testing.StrategyError as exc:
            print(exc)


def compare_options(args):
    return dict(
        max_examples=args.examples,
        ignore_output=args.ignore_output,
        ignore_files=args.ignore_files,
        compare_messages=args.compare_messages,
        float_tol=args.float_tol,
    )


def print_verdict(same, message):
    if same:
        summary, _, rest = message.partition("\n\n")
        print(f"PASS: {summary}\nThe refactor looks functionally the same.")
        if rest:
            print(f"\n{rest}")
    else:
        print(f"FAIL: the versions behave differently.\n{message}")


def compare_commits(args):
    with checkout_versions(args.repo, args.commit1, args.commit2, keep=args.keep) as (v1, v2):
        # Each version is imported and run in its own worker process.
        function = None if args.all else args.function
        with VersionRunner(v1, args.file, function, "Version1", args.timeout) as run1, \
             VersionRunner(v2, args.file, function, "Version2", args.timeout) as run2:
            # Stand-ins for the code's own classes, described by Version1.
            user_types = UserTypes(run1.describe_class)
            if args.strategies:
                file_dir = (v1 / args.file).parent
                load_strategies_file(args.strategies, user_types, [file_dir, v1])
            if args.all:
                return compare_all(args, run1, run2, user_types)

            ask = ask_type if sys.stdin.isatty() else None
            print(f"\nComparing {args.file}:{args.function}")
            same, message = Testing.compare(
                run1, run2, args.arg_types, ask=ask, user_types=user_types,
                **compare_options(args),
            )

    print("\n===========================")
    print_verdict(same, message)
    return 0 if same else 1


def compare_all(args, run1, run2, user_types):
    """Compare every function both versions define; print a summary."""
    names1, names2 = run1.list_functions(), run2.list_functions()
    shared = [n for n in names1 if n in names2]
    only1 = [n for n in names1 if n not in names2]
    only2 = [n for n in names2 if n not in names1]
    print(f"\nComparing {len(shared)} function(s) in {args.file}")

    results = []
    for name in shared:
        print(f"\n--------------- {name} ---------------")
        try:
            run1.use(name)
            run2.use(name)
            same, message = Testing.compare(
                run1, run2, args.arg_types, ask=None, user_types=user_types,
                strict_args=False, **compare_options(args),
            )
        except (LoadError, Testing.StrategyError) as exc:
            print(f"Skipped: {exc}")
            results.append((name, "SKIPPED", str(exc)))
            continue
        print_verdict(same, message)
        results.append((name, "PASS" if same else "FAIL", message))

    print("\n===========================")
    for name, verdict, message in results:
        print(f"{verdict:<8} {name}")
        if verdict == "FAIL":
            print("".join(f"         {line}\n" for line in message.splitlines()), end="")
        elif verdict == "SKIPPED":
            print(f"         {message}")
    if only1:
        print(f"Only in Version1 (not compared): {', '.join(only1)}")
    if only2:
        print(f"Only in Version2 (not compared): {', '.join(only2)}")

    verdicts = [v for _, v, _ in results]
    print(f"\n{verdicts.count('PASS')} passed, {verdicts.count('FAIL')} failed, "
          f"{verdicts.count('SKIPPED')} skipped")
    if "FAIL" in verdicts:
        return 1
    return 0 if "PASS" in verdicts else 2


def main(argv=None):
    try:
        args = parse_args(argv)
        return compare_commits(args)
    except (GitError, LoadError, Testing.StrategyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
