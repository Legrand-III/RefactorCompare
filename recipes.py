"""Plain-data stand-ins for the user's own classes and objects.

The main process never imports the code being compared, so it can't create
or hold a real instance of, say, `Point`. Instead:

- it describes the object it wants as a recipe, Build("shapes", "Point",
  args, kwargs), and each worker builds the real object from its own
  version of the class (`UserCode.build`);
- type hints that mention the user's classes are sent from a worker as
  tagged data (`UserCode.encode_hint`) and turned back into types in the
  main process (usertypes.py);
- objects of the user's classes coming back from a call (return values,
  arguments after the call) are turned into ObjectSnapshots, which can be
  compared in the main process (`UserCode.snapshot`).

Only this module's classes cross between processes, so it must not import
the user's code or Hypothesis.
"""

import copy
import enum
import importlib
import inspect
import pickle
import sys
import typing
from pathlib import Path


class Build:
    """Recipe for an object: call module.qualname(*args, **kwargs)."""

    def __init__(self, module, qualname, args, kwargs):
        self.module, self.qualname = module, qualname
        self.args, self.kwargs = tuple(args), dict(kwargs)

    def __repr__(self):
        parts = [repr(a) for a in self.args] + [f"{k}={v!r}" for k, v in self.kwargs.items()]
        return f"{self.qualname}({', '.join(parts)})"

    def __eq__(self, other):
        return isinstance(other, Build) and (
            self.module, self.qualname, self.args, self.kwargs
        ) == (other.module, other.qualname, other.args, other.kwargs)


class EnumMember:
    """Recipe for (or snapshot of) a member of one of the user's Enums."""

    def __init__(self, module, qualname, name):
        self.module, self.qualname, self.name = module, qualname, name

    def __repr__(self):
        return f"{self.qualname}.{self.name}"

    def __eq__(self, other):
        return isinstance(other, EnumMember) and (self.qualname, self.name) == (
            other.qualname, other.name)

    def __hash__(self):
        return hash((self.qualname, self.name))


class ObjectSnapshot:
    """An object of one of the user's classes, as seen from outside.

    If the class defines its own __repr__ (dataclasses do), the snapshot is
    that text. Otherwise it is the object's attributes, so two objects with
    the same attribute values count as equal.
    """

    def __init__(self, qualname, state=None, text=None):
        self.qualname, self.state, self.text = qualname, state, text

    def __repr__(self):
        if self.text is not None:
            return self.text
        attrs = ", ".join(f"{k}={v!r}" for k, v in self.state.items())
        return f"{self.qualname}({attrs})"

    def __eq__(self, other):
        return isinstance(other, ObjectSnapshot) and (self.qualname, self.state, self.text) == (
            other.qualname, other.state, other.text)

    def __hash__(self):
        return hash((self.qualname, self.text))


class UnusableHint:
    """A type hint that can't be used to generate inputs in the main process."""

    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return self.text


class BuildError(Exception):
    """Building an argument from its recipe failed."""


def find_class(module, qualname):
    """Look up module.qualname in this process; returns the object or raises LookupError."""
    try:
        obj = importlib.import_module(module)
    except Exception as exc:
        raise LookupError(f"can't import module {module}: {exc!r}") from None
    for part in qualname.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            raise LookupError(f"{qualname} not found in module {module}") from None
    return obj


class UserCode:
    """Knows which classes belong to the code being compared (worker side).

    `root` is the version's checkout. With root=None nothing counts as user
    code, which is what the in-process LocalRunner wants.
    """

    def __init__(self, root=None):
        self.root = Path(root).resolve() if root is not None else None

    def is_user_class(self, cls):
        if self.root is None or not isinstance(cls, type):
            return False
        module_file = getattr(sys.modules.get(cls.__module__), "__file__", None)
        if not module_file:
            return False
        try:
            Path(module_file).resolve().relative_to(self.root)
            return True
        except ValueError:
            return False

    # ----- type hints -----

    def _mentions_user_class(self, tp):
        if self.is_user_class(tp):
            return True
        if isinstance(tp, (list, tuple)):
            return any(self._mentions_user_class(a) for a in tp)
        return any(self._mentions_user_class(a) for a in typing.get_args(tp))

    def encode_hint(self, tp):
        """Turn a type hint into tagged data the main process can rebuild.

        ("class", module, qualname)    one of the user's classes
        ("generic", origin, [args])    e.g. list[Point], Optional[Point]
        ("list", [items])              the [int, str] inside Callable[[int, str], X]
        ("plain", pickled)             anything else, e.g. int or list[int]
        ("unusable", text)             can't be sent
        """
        if self.is_user_class(tp):
            return ("class", tp.__module__, tp.__qualname__)
        if isinstance(tp, list):
            return ("list", [self.encode_hint(a) for a in tp])
        origin = typing.get_origin(tp)
        if origin is not None and self._mentions_user_class(tp):
            return ("generic", self.encode_hint(origin),
                    [self.encode_hint(a) for a in typing.get_args(tp)])
        try:
            return ("plain", pickle.dumps(tp))
        except Exception:
            return ("unusable", repr(tp))

    def describe_class(self, module, qualname):
        """What the main process needs to generate objects of a user class."""
        cls = find_class(module, qualname)
        if not isinstance(cls, type):
            raise LookupError(f"{qualname} in module {module} is not a class")
        if issubclass(cls, enum.Enum):
            return {"enum": [m.name for m in cls]}
        try:
            init_hints = typing.get_type_hints(cls.__init__)
        except Exception:
            init_hints = {}
        try:
            signature = inspect.signature(cls)
        except (TypeError, ValueError):
            return {"parameters": None}
        return {"parameters": describe_signature(signature, init_hints, self.encode_hint)}

    # ----- values going into a call -----

    def build(self, value):
        """Replace every recipe inside `value` with the real object."""
        if isinstance(value, Build):
            cls = self._lookup(value.module, value.qualname)
            args = [self.build(a) for a in value.args]
            kwargs = {k: self.build(v) for k, v in value.kwargs.items()}
            try:
                return cls(*args, **kwargs)
            except Exception as exc:
                raise BuildError(f"{value!r} raised {type(exc).__qualname__}: {exc}") from None
        if isinstance(value, EnumMember):
            return getattr(self._lookup(value.module, value.qualname), value.name)
        if type(value) in (list, tuple, set, frozenset):
            return type(value)(self.build(v) for v in value)
        if type(value) is dict:
            return {self.build(k): self.build(v) for k, v in value.items()}
        return value

    def _lookup(self, module, qualname):
        try:
            return find_class(module, qualname)
        except LookupError as exc:
            raise BuildError(str(exc)) from None

    # ----- values coming out of a call -----

    def snapshot(self, value, _active=None):
        """Copy `value`, replacing objects of user classes with ObjectSnapshots."""
        if self.root is None:
            return copy.deepcopy(value)
        active = _active if _active is not None else set()
        if id(value) in active:
            return ObjectSnapshot("<cycle>", text="<...>")
        kind = type(value)
        if kind in (list, tuple, set, frozenset, dict) or self.is_user_class(kind):
            active = active | {id(value)}
        if kind in (list, tuple):
            return kind(self.snapshot(v, active) for v in value)
        if kind in (set, frozenset):
            try:
                return kind(self.snapshot(v, active) for v in value)
            except TypeError:
                return value
        if kind is dict:
            return {self.snapshot(k, active): self.snapshot(v, active) for k, v in value.items()}
        if not self.is_user_class(kind):
            return copy.deepcopy(value)
        if isinstance(value, enum.Enum):
            return EnumMember(kind.__module__, kind.__qualname__, value.name)
        if kind.__repr__ is not object.__repr__:
            try:
                return ObjectSnapshot(kind.__qualname__, text=repr(value))
            except Exception:
                pass
        return ObjectSnapshot(kind.__qualname__, state={
            name: self.snapshot(attr, active) for name, attr in _attributes(value).items()
        })


def _attributes(obj):
    attrs = dict(getattr(obj, "__dict__", {}))
    for cls in type(obj).__mro__:
        for name in getattr(cls, "__slots__", ()):
            if name not in ("__dict__", "__weakref__") and hasattr(obj, name):
                attrs.setdefault(name, getattr(obj, name))
    return attrs


def describe_signature(signature, hints, encode_hint, self_class=None):
    """List parameters as plain data that can be sent between processes.

    Each entry is a dict with "name", "kind" ("positional", "keyword" or
    "var"), "has_default" and "hint" (an encoded hint, or None). With
    `self_class`, the first parameter (self) gets that class as its hint.
    """
    params = []
    for index, (name, param) in enumerate(signature.parameters.items()):
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            kind = "var"
        elif param.kind == param.KEYWORD_ONLY:
            kind = "keyword"
        else:
            kind = "positional"
        hint = None
        if index == 0 and self_class is not None:
            hint = ("class", self_class.__module__, self_class.__qualname__)
        elif name in hints:
            hint = encode_hint(hints[name])
        params.append({
            "name": name,
            "kind": kind,
            "has_default": param.default is not param.empty,
            "hint": hint,
        })
    return params
