"""Generating inputs that are objects of the user's own classes.

The main process never imports the code being compared, so for each of the
user's classes it creates a stand-in class with the same name. Calling a
stand-in, e.g. Point(1, y=2), doesn't make a Point; it makes a recipe
(recipes.Build) that each worker turns into a real Point using its own
version of the class. So Hypothesis strategies can work with the stand-ins
as if they were the real classes:

- by default, objects are built from the class's constructor, generating
  each constructor argument from its type hint (like st.builds);
- a --strategies file can register its own strategy for a class:

      from hypothesis import strategies as st
      from shapes import Point            # gives the stand-in

      st.register_type_strategy(Point, st.builds(Point, x=st.integers(0, 9),
                                                        y=st.integers(0, 9)))

Classes are described by Version1's worker.
"""

import importlib.abc
import importlib.machinery
import pickle
import runpy
import sys
import types
from pathlib import Path

from hypothesis import strategies as st

from loader import LoadError
from recipes import Build, EnumMember, UnusableHint


class StrategyError(RuntimeError):
    pass


class UserTypes:
    """The stand-in classes for one comparison run.

    `describe_class(module, qualname)` asks a worker about a class (see
    recipes.UserCode.describe_class). With None, hints that mention the
    user's classes can't be used.
    """

    def __init__(self, describe_class=None):
        self._describe = describe_class
        self._stand_ins = {}

    def stand_in(self, module, qualname):
        """The stand-in class for module.qualname, created on first use."""
        key = (module, qualname)
        if key not in self._stand_ins:
            if self._describe is None:
                raise StrategyError(f"can't generate objects of {qualname} here")
            description = self._describe(module, qualname)
            cls = _make_stand_in(module, qualname, description)
            self._stand_ins[key] = cls
            st.register_type_strategy(
                cls, st.deferred(lambda: self._default_strategy(cls, description)))
        return self._stand_ins[key]

    def hint(self, encoded):
        """Turn a hint encoded by recipes.UserCode.encode_hint back into a type."""
        if encoded is None:
            return None
        tag, *rest = encoded
        if tag == "class":
            return self.stand_in(*rest)
        if tag == "list":
            return [self.hint(item) for item in rest[0]]
        if tag == "generic":
            origin, args = self.hint(rest[0]), tuple(self.hint(a) for a in rest[1])
            if any(isinstance(a, UnusableHint) for a in (origin, *args)):
                return UnusableHint("a type that can't be rebuilt")
            try:
                return origin[args]
            except TypeError:
                return UnusableHint(f"{origin}[{', '.join(map(repr, args))}]")
        if tag == "plain":
            try:
                return pickle.loads(rest[0])
            except Exception:
                return UnusableHint("a type that only exists in the code being compared")
        return UnusableHint(rest[0])

    def _default_strategy(self, cls, description):
        """Build objects from the constructor, like st.builds(cls)."""
        name = cls.__qualname__
        if "enum" in description:
            return st.sampled_from([getattr(cls, member) for member in description["enum"]])
        params = description["parameters"]
        if params is None:
            raise StrategyError(f"can't tell what {name}'s constructor needs; "
                                f"register a strategy for {name} in a --strategies file")
        positional, keyword = [], {}
        for param in params:
            if param["kind"] == "var":
                continue
            hint = self.hint(param["hint"])
            if hint is None and param["has_default"]:
                continue
            if hint is None or isinstance(hint, UnusableHint):
                problem = "has no type hint" if hint is None else f"has type hint {hint}"
                raise StrategyError(
                    f"can't build {name}: constructor parameter '{param['name']}' {problem}. "
                    f"Add a type hint, or register a strategy for {name} in a --strategies file")
            strategy = st.from_type(hint)
            if param["kind"] == "positional":
                positional.append(strategy)
            else:
                keyword[param["name"]] = strategy
        return st.builds(cls, *positional, **keyword)


def _make_stand_in(module, qualname, description):
    def __new__(cls, *args, **kwargs):
        return Build(module, qualname, args, kwargs)

    attrs = {"__new__": __new__, "__module__": module, "__qualname__": qualname,
             "__doc__": f"Stand-in for {qualname}: calling it makes a recipe."}
    for member in description.get("enum", ()):
        attrs[member] = EnumMember(module, qualname, member)
    return type(qualname.rsplit(".", 1)[-1], (), attrs)


# ----- the --strategies file -----

class _StandInModule(types.ModuleType):
    """What `import shapes` gives a strategies file: its classes are stand-ins."""

    def __init__(self, name, user_types, is_package):
        super().__init__(name)
        if is_package:
            self.__path__ = []      # lets `from pkg.shapes import X` work too
        self._user_types = user_types

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        try:
            return self._user_types.stand_in(self.__name__, attr)
        except LoadError as exc:
            raise AttributeError(f"{self.__name__}.{attr}: {exc}") from None


class _StandInFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, user_types, search_paths):
        self.user_types = user_types
        self.search_paths = [str(p) for p in search_paths]

    def _real_spec(self, name):
        """The spec of module `name` in the checkout, or None if it isn't there."""
        locations, spec = self.search_paths, None
        for depth, part in enumerate(name.split(".")):
            if locations is None:
                return None             # parent is a plain module, not a package
            dotted = ".".join(name.split(".")[: depth + 1])
            spec = importlib.machinery.PathFinder.find_spec(dotted, list(locations))
            if spec is None:
                return None
            locations = spec.submodule_search_locations
        return spec

    def find_spec(self, name, path=None, target=None):
        real = self._real_spec(name)
        if real is None:
            return None
        return importlib.machinery.ModuleSpec(
            name, self, is_package=real.submodule_search_locations is not None)

    def create_module(self, spec):
        return _StandInModule(spec.name, self.user_types,
                              spec.submodule_search_locations is not None)

    def exec_module(self, module):
        pass


def load_strategies_file(path, user_types, search_paths):
    """Run the user's --strategies file.

    While it runs, importing a module from the code being compared (found
    on `search_paths`, i.e. Version1's checkout) gives stand-ins instead of
    the real classes. Anything else, e.g. `hypothesis`, imports normally.
    """
    path = Path(path)
    if not path.is_file():
        raise StrategyError(f"strategies file {path} does not exist")
    finder = _StandInFinder(user_types, search_paths)
    modules_before = set(sys.modules)
    sys.meta_path.insert(0, finder)
    try:
        runpy.run_path(str(path), run_name="_refactorcompare_strategies")
    except StrategyError:
        raise
    except Exception as exc:
        raise StrategyError(f"running {path} failed: {exc!r}") from exc
    finally:
        sys.meta_path.remove(finder)
        for name in set(sys.modules) - modules_before:
            if isinstance(sys.modules[name], _StandInModule):
                del sys.modules[name]
