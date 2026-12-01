"""Ships functions defined in a notebook (Jupyter, Colab, IPython) as a module.

A notebook has no file to upload, so ``deploy()`` writes one: the source of each decorated
function, plus what it uses from the notebook, found by name: modules become imports, objects
from installed packages become ``from … import``, functions and classes defined in the notebook
are copied (and what they use, in turn), and plain constants are copied by value. Anything else
(an open file, a loaded model) cannot travel; deploy() says which name to move into the function.

The registration decorators (``@app.function(...)`` and the like) are dropped from the copy;
their options travel in the deployment manifest instead. Other decorators (``@tb.enter``,
``@dataclass``…) are kept.
"""

from __future__ import annotations

import ast
import builtins
import inspect
import linecache
import os
import sys
import textwrap
import types
from typing import Any, Dict, List, Set

MODULE = "tb_notebook"

_REGISTRATION = {"function", "endpoint", "asgi", "realtime", "task_queue", "schedule", "cls"}


class NotebookCodeError(Exception):
    """A notebook function uses something that cannot be sent to Tensorbase."""


def in_notebook(func) -> bool:
    """True for a function or class defined in a notebook cell (or another file-less __main__)."""
    if getattr(func, "__module__", None) != "__main__":
        return False
    mod = sys.modules.get("__main__")
    glb = getattr(func, "__globals__", None)
    if glb is None:  # a class: its methods carry the globals
        glb = vars(mod) if mod else {}
    path = glb.get("__file__")
    return not path or not os.path.isfile(path)  # Jupyter: none; python - : "<stdin>"


def _globals_of(obj) -> dict:
    g = getattr(obj, "__globals__", None)
    if g is not None:
        return g
    for v in vars(obj).values():
        f = v.__func__ if isinstance(v, (staticmethod, classmethod)) else v
        if isinstance(f, property):
            f = f.fget
        g = getattr(f, "__globals__", None)
        if g is not None:
            return g
    mod = sys.modules.get(getattr(obj, "__module__", "__main__"))
    return vars(mod) if mod else {}


def _literal(v) -> bool:
    try:
        return ast.literal_eval(repr(v)) == v and type(ast.literal_eval(repr(v))) is type(v)
    except Exception:  # noqa: BLE001
        return False


def _cell_class(cls) -> "str | None":
    """A notebook class's source. inspect finds classes through their module's file, which a
    notebook does not have, so look through the cells IPython keeps in linecache: the latest
    cell that defines a top-level class of that name (at __firstlineno__ when Python records it)."""
    want_line = getattr(cls, "__firstlineno__", None)
    found = None
    for fname, entry in list(linecache.cache.items()):
        if os.path.isfile(fname) or len(entry) < 3:
            continue
        text = "".join(entry[2])
        if f"class {cls.__name__}" not in text:
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                if want_line is None or want_line in (node.lineno, first):
                    found = "".join(entry[2][first - 1:node.end_lineno])
    return found


def _source(obj) -> "str | None":
    try:
        return textwrap.dedent(inspect.getsource(obj))
    except (OSError, TypeError):
        pass
    if inspect.isclass(obj):
        src = _cell_class(obj)
        return textwrap.dedent(src) if src else None
    return None


def _bound_names(node: ast.AST) -> Set[str]:
    """Names a definition binds inside itself (parameters, assignments, imports, nested defs)."""
    out: Set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.add(n.id)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                out.add((a.asname or a.name).split(".")[0])
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not node:
            out.add(n.name)
    return out


def _used_names(node: ast.AST) -> List[str]:
    seen: Dict[str, None] = {}
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            seen.setdefault(n.id, None)
    bound = _bound_names(node)
    own = getattr(node, "name", None)
    return [n for n in seen if n not in bound and n != own]


class _Writer:
    def __init__(self):
        self.imports: Dict[str, None] = {}
        self.values: List[str] = []
        self.defs: List[str] = []
        self.done: Dict[str, Any] = {}
        self.tensorbase = False

    def _tb(self) -> str:
        if not self.tensorbase:
            self.imports["import tensorbase as _tb_"] = None
            self.tensorbase = True
        return "_tb_"

    # ---- definitions copied from the notebook

    def definition(self, obj, strip_registration: bool) -> str:
        """Copies a notebook function or class (and what it uses); returns its name."""
        name = obj.__name__
        if self.done.get(name) is obj:
            return name
        if name in self.done:
            raise NotebookCodeError(f"two different notebook objects are named {name!r}")
        self.done[name] = obj
        src = _source(obj)
        if src is None:
            raise NotebookCodeError(f"cannot read the source of {name!r}; define it in a notebook cell")
        tree = ast.parse(src)
        node = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))), None)
        if node is None or node.name != name:
            raise NotebookCodeError(f"cannot find the definition of {name!r} in its cell (lambdas cannot be deployed)")
        glb = _globals_of(obj)
        if strip_registration:
            node.decorator_list = [d for d in node.decorator_list if not self._registration(d, glb)]
        for used in _used_names(node):
            if used in glb:
                self.global_value(used, glb[used])
            elif not hasattr(builtins, used):
                pass  # defined later in the notebook, or a typo: it fails there as it would here
        self.defs.append(ast.unparse(node))
        return name

    @staticmethod
    def _registration(dec: ast.expr, glb: dict) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        import tensorbase
        from ._app import App
        if isinstance(target, ast.Attribute) and target.attr in _REGISTRATION and isinstance(target.value, ast.Name):
            base = glb.get(target.value.id)
            return isinstance(base, App) or base is tensorbase
        if isinstance(target, ast.Name) and target.id in _REGISTRATION:
            return glb.get(target.id) is getattr(tensorbase, target.id, None)
        return False

    # ---- globals the copied code uses

    def global_value(self, name: str, v: Any) -> None:
        if name in self.done and self.done[name] is v:
            return
        from ._app import App, Cls, Function

        if isinstance(v, types.ModuleType):
            mod = v.__name__
            if mod == "__main__":
                raise NotebookCodeError(f"{name!r} is the notebook itself")
            self.imports[f"import {mod}" if name == mod else f"import {mod} as {name}"] = None
        elif isinstance(v, (Function, Cls)):
            fn = v._fn if isinstance(v, Cls) else v
            self.values.append(f"{name} = {self._tb()}._notebook.Remote({fn.app_name!r}, {fn.name!r})")
        elif isinstance(v, App):
            self.values.append(f"{name} = {self._tb()}.App({v.name!r})")
        elif (inspect.isfunction(v) or inspect.isclass(v)) and in_notebook(v):
            self.definition(v, strip_registration=False)
            if v.__name__ != name:
                self.values.append(f"{name} = {v.__name__}")
        elif self._importable(name, v):
            pass
        elif _literal(v):
            self.values.append(f"{name} = {v!r}")
        else:
            raise NotebookCodeError(
                f"the notebook function uses {name!r} ({type(v).__name__}), which cannot be sent to Tensorbase: "
                "create it inside the function (or in on_start), or move it into a .py file next to the notebook")
        self.done[name] = v

    def _importable(self, name: str, v: Any) -> bool:
        mod = getattr(v, "__module__", None)
        if not isinstance(mod, str) or mod == "__main__" or mod not in sys.modules:
            return False
        m = sys.modules[mod]
        for attr in (getattr(v, "__qualname__", None), getattr(v, "__name__", None), name):
            if isinstance(attr, str) and attr.isidentifier() and getattr(m, attr, None) is v:
                self.imports[f"from {mod} import {attr}" + ("" if attr == name else f" as {name}")] = None
                return True
        return False

    def source(self, footer: List[str]) -> str:
        parts = ["# Generated by tensorbase from a notebook: the deployed functions and what they use.", ""]
        parts += list(self.imports) + [""] + self.values + [""]
        for d in self.defs:
            parts += [d, "", ""]
        parts += footer
        return "\n".join(parts).rstrip() + "\n"


def module_source(fns) -> str:
    """The module that holds the notebook functions fns (Function objects) under their own
    names, with the attributes the runner reads (on_start, realtime, schemas)."""
    w = _Writer()
    footer: List[str] = []
    for fn in fns:
        obj = fn.func
        name = w.definition(obj, strip_registration=True)
        o = fn.options
        glb = _globals_of(obj)

        def ref(value, what: str) -> str:
            for k, x in glb.items():
                if x is value:
                    w.global_value(k, x)
                    return k
            if inspect.isfunction(value) or inspect.isclass(value):
                return w.definition(value, strip_registration=False)
            raise NotebookCodeError(f"the {what} of {fn.name!r} must be defined at the top level of the notebook")

        if inspect.isfunction(obj):
            if o.get("on_start") is not None:
                footer.append(f"{name}.__tb_on_start__ = {ref(o['on_start'], 'on_start function')}")
            if fn.kind == "realtime":
                footer.append(f"{name}.__tb_kind__ = 'realtime'")
            if o.get("inputs") is not None:
                footer.append(f"{name}.__tb_inputs__ = {ref(o['inputs'], 'inputs schema')}")
            if o.get("outputs") is not None:
                footer.append(f"{name}.__tb_outputs__ = {ref(o['outputs'], 'outputs schema')}")
    return w.source(footer)


class Remote:
    """Another deployed function, used by a notebook function: looked up on first use."""

    def __init__(self, app: str, name: str):
        self._app, self._name, self._fn = app, name, None

    def __getattr__(self, attr: str):
        if self._fn is None:
            from ._app import Function
            self._fn = Function.lookup(self._app, self._name)
        return getattr(self._fn, attr)

