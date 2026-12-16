"""Import one version's file and find functions in it.

Meant to run inside that version's own worker process (see runner.py), so
there is no need to keep the two versions' modules apart here: each process
has its own module cache, and the version's folders can stay on sys.path for
imports made later, e.g. inside the function body.
"""

import importlib.util
import inspect
import sys
from pathlib import Path


class LoadError(RuntimeError):
    pass


def module_name_for(path):
    """The name the file is imported under: its own name (`shapes` for
    shapes.py), so that `from shapes import Point` elsewhere, e.g. in a
    --strategies file or a helper module, means the same module. If that name
    is already taken by the standard library or an installed package, a
    prefixed name is used instead."""
    stem = Path(path).stem
    if stem.isidentifier() and stem not in sys.modules:
        try:
            taken = importlib.util.find_spec(stem) is not None
        except (ImportError, ValueError):
            taken = True
        if not taken:
            return stem
    return f"_refactorcompare_{stem}"


def load_module(version_root, file_path, tag):
    """Import `file_path` from the checkout at `version_root`."""
    root = Path(version_root).resolve()
    full = (root / file_path).resolve()
    if not full.is_file():
        raise LoadError(f"{file_path} does not exist in {tag}")

    module_name = module_name_for(full)     # decided before the checkout is on sys.path
    sys.path[:0] = [str(full.parent), str(root)]
    spec = importlib.util.spec_from_file_location(module_name, full)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise LoadError(f"importing {file_path} from {tag} failed: {exc!r}") from exc
    return module


def find_function(module, func_name, file_path, tag):
    """Return (callable, self_class) for `func_name` in `module`.

    `func_name` may be dotted, e.g. "Calculator.add". For an instance method
    (a plain function defined in a class) self_class is that class, and the
    callable is the plain function, which takes `self` as its first argument.
    Otherwise self_class is None.
    """
    owner, obj = None, module
    for part in func_name.split("."):
        try:
            owner, obj = obj, getattr(obj, part)
        except AttributeError:
            raise LoadError(f"{func_name} not found in {file_path} ({tag})") from None
    if not callable(obj):
        raise LoadError(f"{func_name} in {file_path} ({tag}) is not callable")
    if inspect.isclass(owner):
        raw = inspect.getattr_static(owner, func_name.rsplit(".", 1)[-1])
        if inspect.isfunction(raw):
            return raw, owner
    return obj, None


def list_functions(module):
    """Names of the functions defined in `module`, in the order they appear:
    plain functions, and the methods of its classes as "Class.method".
    Dunder methods such as __init__ are left out."""
    names = []
    for name, obj in vars(module).items():
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(obj):
            names.append(name)
        elif inspect.isclass(obj):
            for attr, raw in vars(obj).items():
                if attr.startswith("__") and attr.endswith("__"):
                    continue
                if isinstance(raw, (staticmethod, classmethod)) or inspect.isfunction(raw):
                    names.append(f"{name}.{attr}")
    return names
