"""Run each version's code in its own long-lived worker process.

The main process never imports the code being compared. Each version gets a
worker (started with the "spawn" method, so it behaves the same on Windows)
that imports the file once and then answers requests: describe a function's
parameters, describe one of the file's classes, list the file's functions,
or call a function. Because every version lives in its own process:

- the versions can't share cached modules, even ones imported inside a
  function body, and can't see each other's global state;
- a call that never returns is stopped after `timeout` seconds and reported
  as ("timed out", timeout); a fresh worker takes over for the next call;
- sys.exit() is reported as ("exited", code), and a hard crash of the
  worker as ("crashed", exit_code), instead of taking the tool down.

Each call also records what the function printed to stdout and stderr, the
exception message if it raised, the state it left its arguments in, the
files it left in its worker's folder, and side effects outside that folder
that aren't checked (see sideeffects.py).
Arguments may contain recipes (recipes.Build) for objects of the user's own
classes; the worker builds the real objects from its own version's classes.
"""

import contextlib
import inspect
import io
import multiprocessing
import pickle
import shutil
import sys
import tempfile
import typing
from typing import NamedTuple

from loader import LoadError, find_function, list_functions, load_module
from recipes import BuildError, UserCode, describe_signature
from sideeffects import Watcher, reset_folder, snapshot_folder

# Limit for starting a worker and importing the user's file, and for
# answering requests that don't run the user's function.
STARTUP_TIMEOUT = 60


class Result(NamedTuple):
    """Everything recorded about one call.

    outcome: (kind, value), e.g. ("returned", 3) or ("raised", "ValueError").
        Exceptions are recorded by class name, so the "same" exception class
        defined separately in each version still counts as the same.
        ("build failed", message) means an argument couldn't be built from
        its recipe, so the function was never called.
    after:   (args, kwargs) as they were once the call finished, so changes
        the function made to its inputs can be compared too.
    stdout, stderr: what the call printed.
    message: str() of the exception, if it raised.
    before:  (args, kwargs) as they were just before the call.
    files:   {path: description} of the files the call left in its folder
        (see sideeffects.snapshot_folder).
    unchecked: side effects outside the folder, e.g. "connected to x:80".

    Everything but `outcome` is None when the call timed out, crashed, or
    its arguments couldn't be built; `files` and `unchecked` are also None
    for calls made in this process (LocalRunner).
    """
    outcome: tuple
    after: tuple = None
    stdout: str = None
    stderr: str = None
    message: str = None
    before: tuple = None
    files: dict = None
    unchecked: list = None


def _exception_message(exc):
    try:
        return str(exc)
    except Exception:
        return "<str() of the exception failed>"


def call(func, args, kwargs, user_code=None, folder=None, watcher=None):
    """Build the arguments, run func on them and record what happened.

    With `folder`, the call runs there, starting from an empty folder, and
    the files it leaves are recorded. With `watcher`, side effects outside
    the folder are noted.
    """
    user_code = user_code or UserCode()
    if folder is not None:
        reset_folder(folder)
    try:
        args = user_code.build(tuple(args))
        kwargs = user_code.build(dict(kwargs))
    except BuildError as exc:
        return Result(("build failed", str(exc)))
    before = (user_code.snapshot(args), user_code.snapshot(kwargs))
    out, err = io.StringIO(), io.StringIO()
    message = None
    watching = watcher.recording() if watcher else contextlib.nullcontext([])
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), watching as notes:
        try:
            outcome = ("returned", func(*args, **kwargs))
        except SystemExit as exc:
            outcome = ("exited", exc.code)
        except Exception as exc:
            outcome = ("raised", type(exc).__qualname__)
            message = _exception_message(exc)
    kind, value = outcome
    if kind == "returned":
        value = user_code.snapshot(value)
    after = (user_code.snapshot(args), user_code.snapshot(kwargs))
    files = snapshot_folder(folder) if folder is not None else None
    unchecked = list(notes) if watcher else None
    return Result((kind, value), after, out.getvalue(), err.getvalue(), message, before,
                  files, unchecked)


def describe_function(func, self_class, user_code):
    try:
        hints = typing.get_type_hints(func)
    except Exception:
        hints = {}
    return describe_signature(inspect.signature(func), hints, user_code.encode_hint, self_class)


def _pack(value):
    """Pickle value to send to the main process, with its repr as a fallback."""
    try:
        return pickle.dumps(value), repr(value)
    except Exception:
        return None, repr(value)


def _unpack(packed):
    payload, text = packed
    if payload is not None:
        try:
            return pickle.loads(payload)
        except Exception:
            pass
    return ReprValue(text)


class ReprValue:
    """Stand-in for a value that couldn't be sent back from the worker. Compared by repr."""

    def __init__(self, text):
        self.text = text

    def __eq__(self, other):
        return isinstance(other, ReprValue) and self.text == other.text

    def __repr__(self):
        return self.text


def _worker(conn, version_root, file_path, tag, folder):
    user_code = UserCode(version_root)
    sys.dont_write_bytecode = True      # imports mustn't write .pyc files into the checkout
    reset_folder(folder)                # also the working directory from now on
    watcher = Watcher(folder)
    watcher.install()
    try:
        module = load_module(version_root, file_path, tag)
    except LoadError as exc:
        conn.send(("error", str(exc)))
        return
    except SystemExit as exc:
        conn.send(("error", f"importing {file_path} from {tag} called sys.exit({exc.code!r})"))
        return
    conn.send(("ready", None))

    functions = {}

    def get(name):
        if name not in functions:
            functions[name] = find_function(module, name, file_path, tag)
        return functions[name]

    while True:
        try:
            request = conn.recv()
        except EOFError:
            return
        if request is None:
            return
        command, *rest = request
        try:
            if command == "call":
                name, args, kwargs = rest
                result = call(get(name)[0], args, kwargs, user_code, folder, watcher)
                answer = (result.outcome[0], _pack(result.outcome[1]),
                          _pack(result.after), _pack(result.before),
                          result.stdout, result.stderr, result.message,
                          result.files, result.unchecked)
            elif command == "describe":
                func, self_class = get(rest[0])
                answer = describe_function(func, self_class, user_code)
            elif command == "describe_class":
                answer = user_code.describe_class(*rest)
            elif command == "list":
                answer = list_functions(module)
            else:
                raise ValueError(f"unknown request {command!r}")
        except (LoadError, LookupError, ValueError, TypeError) as exc:
            conn.send(("error", str(exc)))
        else:
            conn.send(("ok", answer))


class LocalRunner:
    """Calls a function directly in this process. Used for plain functions,
    e.g. in unit tests; it has no timeout or crash protection."""

    def __init__(self, func):
        self.func = func
        self.parameters = describe_function(func, None, UserCode())

    def __call__(self, args, kwargs):
        return call(self.func, args, kwargs)


def as_runner(obj):
    return obj if isinstance(obj, (LocalRunner, VersionRunner)) else LocalRunner(obj)


class VersionRunner:
    """Runs one version's code in a separate, killable process.

    `func_name` picks the function to compare; it can be None and chosen
    later with use(). `parameters` describes that function's parameters (see
    recipes.describe_signature). Calling the runner with (args, kwargs)
    returns a Result like `call` does.
    """

    def __init__(self, version_root, file_path, func_name, tag, timeout):
        # The worker's own folder: its working directory, emptied before each call.
        self.folder = tempfile.mkdtemp(prefix=f"refactorcompare_{tag}_")
        self.target = (str(version_root), file_path, tag, self.folder)
        self.file_path = file_path
        self.tag = tag
        self.timeout = timeout
        self.func_name = None
        self.parameters = None
        self._ctx = multiprocessing.get_context("spawn")
        self._proc = None
        self._conn = None
        try:
            self._start()
            if func_name is not None:
                self.use(func_name)
        except BaseException:
            self.close()                # also removes the folder
            raise

    def _start(self):
        parent_conn, child_conn = self._ctx.Pipe()
        proc = self._ctx.Process(target=_worker, args=(child_conn, *self.target), daemon=True)
        proc.start()
        child_conn.close()
        self._proc, self._conn = proc, parent_conn

        if not parent_conn.poll(STARTUP_TIMEOUT):
            self._kill()
            raise LoadError(f"importing {self.file_path} from {self.tag} "
                            f"took longer than {STARTUP_TIMEOUT}s")
        try:
            status, detail = parent_conn.recv()
        except EOFError:
            proc.join()
            code = proc.exitcode
            self._kill()
            raise LoadError(f"the {self.tag} process exited while importing "
                            f"{self.file_path} (exit code {code})") from None
        if status == "error":
            self._kill()
            raise LoadError(detail)

    def _kill(self):
        if self._proc is not None:
            self._proc.kill()
            self._proc.join()
            self._conn.close()
        self._proc = self._conn = None

    def _request(self, *request):
        """Send a request that doesn't run the user's function; return the answer."""
        if self._proc is None:
            self._start()
        self._conn.send(request)
        if not self._conn.poll(STARTUP_TIMEOUT):
            self._kill()
            raise LoadError(f"the {self.tag} process stopped answering")
        try:
            status, answer = self._conn.recv()
        except EOFError:
            self._kill()
            raise LoadError(f"the {self.tag} process exited unexpectedly") from None
        if status == "error":
            raise LoadError(answer)
        return answer

    def use(self, func_name):
        """Compare `func_name` from now on (it may be "Class.method")."""
        self.parameters = self._request("describe", func_name)
        self.func_name = func_name

    def list_functions(self):
        return self._request("list")

    def describe_class(self, module, qualname):
        return self._request("describe_class", module, qualname)

    def __call__(self, args, kwargs):
        if self._proc is None:
            self._start()
        self._conn.send(("call", self.func_name, args, kwargs))

        if not self._conn.poll(self.timeout):
            self._kill()
            return Result(("timed out", self.timeout))
        try:
            status, answer = self._conn.recv()
        except EOFError:
            self._proc.join()
            code = self._proc.exitcode
            self._kill()
            return Result(("crashed", code))
        if status == "error":
            raise LoadError(answer)
        kind, value, after, before, stdout, stderr, message, files, unchecked = answer
        return Result((kind, _unpack(value)), _unpack(after), stdout, stderr, message,
                      _unpack(before), files, unchecked)

    def close(self):
        if self._proc is not None:
            try:
                self._conn.send(None)
            except OSError:
                pass
            self._proc.join(1)
            self._kill()
        shutil.rmtree(self.folder, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
