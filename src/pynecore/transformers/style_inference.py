"""
Which inputs of a script only change how its drawings LOOK (style inference).

A study's compute key holds its compute inputs: every value a member picks for one
is its own runner. An input that only reaches the look of what the script draws
(a color, a transparency, a width, a line or border style, a text size, color or
alignment, a plot's display) changes no number and no geometry, so it need not be
part of the key. This pass decides that per input by following each input's value
through the script as written (the ``@script.indicator`` entry's ``input.*``
parameters), over the import-normalized AST:

- a STYLE input reaches only the look arguments of drawing and plot calls
  (``lib_types.json`` names every built-in's parameters, so ``line.new``'s
  ``color`` and ``label.set_textsize``'s ``size`` are known), possibly through
  ``color.new``, simple arithmetic, a conditional choice, a pure helper the script
  defines, a ``match`` over the input's own options or a constant tuple it sits in;
- a COMPUTE input reaches anything else: a condition that gates more than look
  assignments (drawing creation, deletion, an array push, a loop), a price, a
  position, a count, an index, an array or field it is stored in, a ``ta.*``
  call, a function the pass does not know, the entry's return. What the pass
  cannot prove is COMPUTE: a mistake costs memory, never a wrong number;
- an UNUSED input is read nowhere (the script draws its default).

For each STYLE input the pass also records HOW its value arrives at each look
argument (the ``Mode``): DIRECT (the input's value, or ``color.new(input, const)``),
RGB (``color.new(input, <alpha the code computes>)``: the input's color with the
drawing's own alpha), AFFINE (a number moved by a constant, ``100 - opacity``, as
the alpha of ``color.new`` or as a width), MAPPED (a pure function of the input
alone over constants: ``match s: case "XS": size.small``), COMPUTED (anything
else: ``max(width, 2)``, a color chosen by another value, an alpha shifted per
tier). The first four can be expressed as a reference to the input; COMPUTED
cannot without running the code.

The analysis is flow-insensitive per variable (every assignment joins), inter-
procedural over the functions the script defines (per-parameter summaries, solved
to a fixpoint), and value-based on conditions (a condition on a style input that
only chooses values for later look arguments is an implicit flow, not a gate).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Iterable

from .import_normalizer import ImportNormalizerTransformer
from .pine_qualifier import CONST as QUAL_CONST, lib_value_qualifier
from .pine_type_infer import lib_types

__all__ = ['Mode', 'Sink', 'InputVerdict', 'classify_source', 'classify_module', 'LOOK_PARAMS']


class Mode(IntEnum):
    """How an input's value arrives at a look argument (higher = further from a plain reference)."""
    DIRECT = 0
    RGB = 1
    AFFINE = 2
    MAPPED = 3
    COMPUTED = 4


#: Namespaces whose functions draw or plot: their look parameters are style sinks, every other parameter a compute sink
DRAWING_NAMESPACES = frozenset({'line', 'label', 'box', 'polyline', 'table', 'linefill'})
PLOT_FUNCTIONS = frozenset({
    'plot', 'plotshape', 'plotchar', 'plotarrow', 'plotcandle', 'plotbar', 'fill', 'bgcolor', 'barcolor', 'hline',
})

#: Parameter names that only set how a drawing or a plot looks
LOOK_PARAMS = frozenset({
    'color', 'style', 'width', 'linewidth', 'linestyle', 'textcolor', 'size', 'textalign', 'text_size', 'text_color',
    'text_halign', 'text_valign', 'text_wrap', 'text_font_family', 'text_formatting', 'bgcolor', 'border_color',
    'border_width', 'border_style', 'line_color', 'fill_color', 'line_style', 'line_width', 'force_overlay', 'display',
    'editable', 'transp', 'tooltip', 'frame_color', 'frame_width', 'wickcolor', 'bordercolor', 'colorup', 'colordown',
    'top_color', 'bottom_color', 'join', 'text', 'position',
})
#: Look parameters whose value is words shown on the chart (a label's text): pass-through text, a look
TEXT_PARAMS = frozenset({'text', 'tooltip'})

#: Lib namespaces whose functions are pure (the result depends on the arguments only)
PURE_NAMESPACES = frozenset({'math', 'str', 'string', 'color', 'format', 'size', 'shape', 'location', 'position',
                             'extend', 'xloc', 'yloc', 'text', 'font', 'display', 'order', 'currency', 'scale',
                             'barmerge', 'plot', 'hline', 'adjustment', 'alert', 'dividends', 'earnings', 'splits'})
#: Stateful functions inside a pure namespace
IMPURE_IN_PURE = frozenset({'math.sum', 'math.random'})
#: Top-level lib functions that are pure
PURE_LIB_FUNCTIONS = frozenset({'na', 'nz', 'int', 'float', 'bool', 'string', 'fixnan_pure'})
#: Python builtins a script calls that are pure
PURE_BUILTINS = frozenset({'int', 'float', 'bool', 'str', 'abs', 'min', 'max', 'round', 'len', 'isinstance'})
#: Methods of a str (or a number) whose result depends on the receiver and the arguments only
PURE_METHODS = frozenset({
    'strip', 'lstrip', 'rstrip', 'lower', 'upper', 'title', 'capitalize', 'casefold', 'isdigit', 'isalpha', 'isnumeric',
    'isdecimal', 'isalnum', 'isspace', 'startswith', 'endswith', 'replace', 'split', 'rsplit', 'find', 'rfind', 'count',
    'zfill', 'ljust', 'rjust', 'center', 'format', 'partition', 'rpartition', 'is_integer', 'bit_length', 'hex',
})

#: Modules whose functions (imported by name) are pure: Python's math, the color type, the engine's safe casts
PURE_MODULES = frozenset({'math', 'pynecore.types.color', 'pynecore.core.safe_convert'})

#: Array calls that only read (gating one of them gates nothing)
ARRAY_READS = frozenset({'array.get', 'array.size', 'array.first', 'array.last', 'array.includes', 'array.indexof'})


@dataclass(frozen=True)
class Sink:
    """One place an input's value ends: a look argument, or something that makes it compute."""
    kind: str               #: 'look' or 'compute'
    where: str              #: e.g. 'line.new(color)' or 'if-gates line.new'
    line: int
    mode: Mode = Mode.COMPUTED
    text: bool = False      #: a look on words (a label's text): only the input's own words stay a look

    def describe(self) -> str:
        if self.kind == 'look':
            return f'{self.where} [{self.mode.name}] @{self.line}'
        return f'{self.where} @{self.line}'


@dataclass
class InputVerdict:
    """The pass's answer for one input."""
    name: str
    verdict: str            #: 'STYLE', 'COMPUTE' or 'UNUSED'
    sinks: list[Sink] = field(default_factory=list)

    @property
    def mode(self) -> Mode | None:
        """The worst way this input reaches a look (None when it reaches none)."""
        modes = [s.mode for s in self.sinks if s.kind == 'look']
        return max(modes) if modes else None

    @property
    def reasons(self) -> list[str]:
        return [s.describe() for s in self.sinks if s.kind == 'compute']


# ---- abstract values -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Val:
    """What an expression carries: the inputs (or parameters) it depends on, each by mode, and whether anything else
    (a price, state, the bar) moves it."""
    labels: tuple[tuple[str, Mode], ...] = ()
    dyn: bool = False

    @staticmethod
    def of(labels: dict[str, Mode], dyn: bool) -> 'Val':
        return Val(tuple(sorted(labels.items())), dyn)

    def lab(self) -> dict[str, Mode]:
        return dict(self.labels)


CONST = Val()
DYN = Val((), True)


def join(*vals: Val) -> Val:
    out: dict[str, Mode] = {}
    dyn = False
    for v in vals:
        dyn = dyn or v.dyn
        for k, m in v.labels:
            out[k] = max(out.get(k, Mode.DIRECT), m)
    return Val.of(out, dyn)


def bump(v: Val, floor: Mode) -> Val:
    return Val.of({k: max(m, floor) for k, m in v.labels}, v.dyn)


def is_const(v: Val) -> bool:
    return not v.labels and not v.dyn


# ---- the analysis ----------------------------------------------------------------------------------------------------

@dataclass
class _Func:
    node: ast.FunctionDef
    key: str                      #: unique key, labels of its parameters are f'#{key}#{name}'
    parent: '_Func | None'
    params: list[str]
    locals: set[str]
    nonlocals: set[str]
    returns: Val = CONST
    pure: bool = True


class _Analysis:
    def __init__(self, module: ast.Module):
        self.module = module
        self.names = lib_types()
        self.env: dict[tuple[str, str], Val] = {}
        self.sinks: dict[str, set[Sink]] = {}
        self.funcs: dict[int, _Func] = {}          # id(FunctionDef) -> _Func
        self.by_scope_name: dict[tuple[str, str], _Func] = {}
        self.aggregates: dict[tuple[str, str], list[ast.expr]] = {}
        self.mutated: set[tuple[str, str]] = set()
        #: containers (arrays, lists) the script binds to a name: what their elements carry, and names bound to the same one
        self.containers: set[tuple[str, str]] = set()
        self.content: dict[tuple[str, str], Val] = {}
        self.alias: dict[tuple[str, str], tuple[str, str]] = {}
        self.entry: _Func | None = None
        #: names imported from a pure module (``from math import floor``)
        self.pure_names: set[str] = {a.asname or a.name for n in module.body if isinstance(n, ast.ImportFrom)
                                     and n.module in PURE_MODULES for a in n.names}
        self.inputs: list[str] = []
        self.changed = False
        self.module_scope = _Func(ast.FunctionDef(name='<module>', args=ast.arguments(
            posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]), body=module.body,
            decorator_list=[], returns=None, type_params=[]), '<module>', None, [], set(), set())
        self._collect(module.body, self.module_scope)

    # -- scopes

    def _collect(self, body: list[ast.stmt], owner: _Func) -> None:
        for node in body:
            for sub in _walk_no_defs(node):
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = sub.name if owner.key == '<module>' else f'{owner.key}.{sub.name}'
                    a = sub.args
                    params = [p.arg for p in a.posonlyargs + a.args + a.kwonlyargs]
                    f = _Func(sub, key, owner, params, set(params), set())
                    for s in ast.walk(sub):
                        if isinstance(s, (ast.Nonlocal, ast.Global)):
                            f.nonlocals.update(s.names)
                    for s in _walk_no_defs_body(sub.body):
                        for t in _assigned_names(s):
                            if t not in f.nonlocals:
                                f.locals.add(t)
                        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            f.locals.add(s.name)
                    self.funcs[id(sub)] = f
                    self.by_scope_name[(owner.key, sub.name)] = f
                    if owner.key == '<module>' and _is_entry(sub):
                        self.entry = f
                    self._collect(sub.body, f)
        if owner.key == '<module>':
            for s in _walk_no_defs_body(body):
                for t in _assigned_names(s):
                    owner.locals.add(t)

    def resolve(self, name: str, fn: _Func) -> str | None:
        """The scope key a name read in ``fn`` binds to (None: a builtin or unknown global)."""
        f: _Func | None = fn
        while f is not None:
            if name in f.locals and name not in f.nonlocals:
                return f.key
            f = f.parent
        return None

    def resolve_func(self, name: str, fn: _Func) -> _Func | None:
        f: _Func | None = fn
        while f is not None:
            if (f.key, name) in self.by_scope_name:
                return self.by_scope_name[(f.key, name)]
            f = f.parent
        return None

    # -- recording

    def sink(self, v: Val, kind: str, where: str, line: int, ctx: Val = CONST, text: bool = False) -> None:
        v = join(v, ctx) if kind == 'look' else v
        for k, m in v.labels:
            s = Sink(kind, where, line, m if kind == 'look' else Mode.COMPUTED, text and kind == 'look')
            bucket = self.sinks.setdefault(k, set())
            if s not in bucket:
                bucket.add(s)
                self.changed = True

    def loc(self, name: str, fn: _Func) -> tuple[str, str]:
        key = (self.resolve(name, fn) or fn.key, name)
        return self.alias.get(key, key)

    def container_of(self, e: ast.expr | None, fn: _Func) -> tuple[str, str] | None:
        """The container a name expression denotes (None: not a container the pass follows)."""
        if isinstance(e, ast.Name):
            k = self.loc(e.id, fn)
            if k in self.containers:
                return k
        return None

    def add_content(self, k: tuple[str, str], v: Val, fn: _Func | None = None) -> None:
        if fn is not None and k[0] != fn.key:
            # a parameter's value stored into an outer container: its flow is no longer followed per call
            own = Val.of({x: m for x, m in v.labels if x.startswith(f'#{fn.key}#')}, False)
            if own.labels:
                self.sink(own, 'compute', 'stored into an outer container', 0)
                v = Val.of({x: m for x, m in v.labels if not x.startswith(f'#{fn.key}#')}, v.dyn)
        old = self.content.get(k, CONST)
        new = join(old, v)
        if new != old:
            self.content[k] = new
            self.changed = True

    def read_content(self, k: tuple[str, str]) -> Val:
        return join(self.content.get(k, CONST), DYN)

    def escape(self, e: ast.expr | None, fn: _Func, where: str, line: int) -> None:
        """A container handed somewhere the pass does not follow: its elements are compute."""
        k = self.container_of(e, fn)
        if k is not None:
            self.sink(self.content.get(k, CONST), 'compute', f'elements of a container {where}', line)

    def _impure(self, fn: _Func) -> None:
        if fn.pure:
            fn.pure = False
            self.changed = True

    def assign_name(self, name: str, v: Val, fn: _Func, line: int) -> None:
        scope = self.resolve(name, fn) or fn.key
        if scope != fn.key:
            # a parameter's value escaping into an outer variable: its flow is no longer followed per call
            own = Val.of({k: m for k, m in v.labels if k.startswith(f'#{fn.key}#')}, False)
            self.sink(own, 'compute', f'stored into outer variable {name}', line)
            self._impure(fn)
        key = (scope, name)
        old = self.env.get(key, CONST)
        new = join(old, v)
        if new != old:
            self.env[key] = new
            self.changed = True

    # -- driving

    def run(self) -> None:
        if self.entry is None:
            raise ValueError('no @script.indicator / @script.strategy / @script.library entry')
        a = self.entry.node.args
        pos = a.posonlyargs + a.args
        defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
        pairs = list(zip(pos, defaults)) + list(zip(a.kwonlyargs, a.kw_defaults))
        for arg, default in pairs:
            if isinstance(default, ast.Call) and _is_input_call(default):
                self.inputs.append(arg.arg)
                self.env[(self.entry.key, arg.arg)] = Val(((arg.arg, Mode.DIRECT),), False)
            else:
                self.env[(self.entry.key, arg.arg)] = DYN
        for f in self.funcs.values():
            if f is not self.entry:
                for p in f.params:
                    self.env[(f.key, p)] = Val(((f'#{f.key}#{p}', Mode.DIRECT),), False)
        for _ in range(500):
            self.changed = False
            self.block(self.module.body, self.module_scope, CONST)
            for f in self.funcs.values():
                self.block(f.node.body, f, CONST)
            if not self.changed:
                break
        else:  # pragma: no cover - a fixpoint that does not settle is a bug in the lattice
            raise RuntimeError('style inference did not reach a fixpoint')

    def verdicts(self) -> list[InputVerdict]:
        out = []
        for name in self.inputs:
            sinks = sorted(self.sinks.get(name, ()), key=lambda s: (s.line, s.kind, s.where))
            if not sinks:
                verdict = 'UNUSED'
            elif any(s.kind == 'compute' for s in sinks):
                verdict = 'COMPUTE'
            else:
                verdict = 'STYLE'
            out.append(InputVerdict(name, verdict, sinks))
        return out

    # -- statements

    def block(self, body: Iterable[ast.stmt], fn: _Func, ctx: Val) -> None:
        for s in body:
            self.stmt(s, fn, ctx)

    def stmt(self, s: ast.stmt, fn: _Func, ctx: Val) -> None:
        line = getattr(s, 'lineno', 0)
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if isinstance(s, ast.ClassDef):
                self.block(s.body, fn, ctx)
            for d in s.decorator_list:
                self.expr(d, fn, ctx)
            return
        if isinstance(s, (ast.Assign, ast.AnnAssign)):
            value = s.value
            if value is None:
                return
            targets = s.targets if isinstance(s, ast.Assign) else [s.target]
            for t in targets:
                self.target(t, value, fn, ctx, line)
            return
        if isinstance(s, ast.AugAssign):
            v = self.expr(s.value, fn, ctx)
            if isinstance(s.target, ast.Name):
                old = self.read_name(s.target.id, fn)
                self.assign_name(s.target.id, join(bump(join(old, v), Mode.COMPUTED), ctx), fn, line)
            else:
                self.store_target(s.target, join(v, ctx), fn, ctx, line)
            return
        if isinstance(s, ast.Expr):
            self.expr(s.value, fn, ctx)
            return
        if isinstance(s, ast.Return):
            v = self.expr(s.value, fn, ctx) if s.value is not None else CONST
            self.escape(s.value, fn, 'returned', line)
            if fn is self.entry or fn is self.module_scope:
                self.sink(v, 'compute', 'returned by the entry', line)
            else:
                new = join(fn.returns, v, ctx)
                if new != fn.returns:
                    fn.returns = new
                    self.changed = True
            return
        if isinstance(s, (ast.If, ast.While)):
            test = self.expr(s.test, fn, ctx)
            self.gate(test, _const_comparison(s.test), s.body + s.orelse, fn, ctx, line,
                      'while' if isinstance(s, ast.While) else 'if')
            return
        if isinstance(s, ast.Match):
            subject = self.expr(s.subject, fn, ctx)
            simple = all(_const_pattern(c.pattern) for c in s.cases) and all(c.guard is None for c in s.cases)
            bodies: list[ast.stmt] = [x for c in s.cases for x in c.body]
            for c in s.cases:
                if c.guard is not None:
                    subject = join(subject, self.expr(c.guard, fn, ctx))
            self.gate(subject, simple, bodies, fn, ctx, line, 'match')
            return
        if isinstance(s, (ast.For, ast.AsyncFor)):
            it = self.iter_value(s.iter, fn, ctx, line)
            self.target_value(s.target, join(it, DYN), fn, ctx, line)
            self.block(s.body + s.orelse, fn, ctx)
            return
        if isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                self.expr(item.context_expr, fn, ctx)
            self.block(s.body, fn, ctx)
            return
        if isinstance(s, ast.Try):
            self.block(s.body + s.orelse + s.finalbody, fn, ctx)
            for h in s.handlers:
                self.block(h.body, fn, ctx)
            return
        if isinstance(s, ast.Assert):
            self.sink(self.expr(s.test, fn, ctx), 'compute', 'assert', line)
            return
        if isinstance(s, ast.Delete):
            for t in s.targets:
                self.expr(t, fn, ctx)
            return
        # Import, Global, Nonlocal, Pass, Break, Continue, Raise: no value flows
        if isinstance(s, ast.Raise) and s.exc is not None:
            self.sink(self.expr(s.exc, fn, ctx), 'compute', 'raise', line)

    def gate(self, test: Val, simple: bool, body: list[ast.stmt], fn: _Func, ctx: Val, line: int, what: str) -> None:
        """A condition: an implicit flow into look-only bodies, a compute sink for anything else."""
        offending = [w for x in body for w in self.offenders(x, fn)]
        if test.labels and offending:
            self.sink(test, 'compute', f'{what} gates {offending[0]}', line)
            inner = ctx
        elif test.labels:
            inner = join(ctx, bump(Val(test.labels, False), Mode.MAPPED if simple else Mode.COMPUTED))
        else:
            inner = ctx
        self.block(body, fn, inner)

    def offenders(self, s: ast.stmt, fn: _Func) -> list[str]:
        """What in a statement is more than choosing values (an empty list: the statement only chooses looks)."""
        if isinstance(s, (ast.Pass,)):
            return []
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant):
            return []
        if isinstance(s, (ast.Break, ast.Continue)):
            return [type(s).__name__.lower()]
        if isinstance(s, ast.Return):
            # an early return skips what follows it: only in a pure helper is that nothing but the value returned
            if fn is self.entry or fn is self.module_scope or not fn.pure:
                return ['an early return']
            return self.expr_offenders(s.value, fn) if s.value is not None else []
        if isinstance(s, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = s.targets if isinstance(s, ast.Assign) else [s.target]
            bad = []
            for t in targets:
                for n in ast.walk(t):
                    if isinstance(n, (ast.Subscript, ast.Attribute)):
                        bad.append('a store into a container or field')
                    elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and self.resolve(n.id, fn) != fn.key:
                        bad.append(f'a store into outer variable {n.id}')
            value = s.value
            return bad + (self.expr_offenders(value, fn) if value is not None else [])
        if isinstance(s, ast.Expr):
            call = s.value
            if isinstance(call, ast.Call):
                name = _dotted(call.func)
                key = _lib_key(name)
                if key is not None and _is_look_setter(key):
                    return [o for a in call.args[1:] + [k.value for k in call.keywords] for o in self.expr_offenders(a, fn)]
                return [f'{name or "a call"}()']
            return self.expr_offenders(call, fn)
        if isinstance(s, (ast.If, ast.While)):
            return self.expr_offenders(s.test, fn) + [o for x in s.body + s.orelse for o in self.offenders(x, fn)]
        if isinstance(s, ast.Match):
            return [o for c in s.cases for x in c.body for o in self.offenders(x, fn)]
        return [type(s).__name__.lower()]

    def expr_offenders(self, e: ast.expr | None, fn: _Func) -> list[str]:
        out = []
        if e is None:
            return out
        for n in ast.walk(e):
            if isinstance(n, ast.Call):
                name = _dotted(n.func)
                key = _lib_key(name)
                if key is not None and (self._pure_lib(key) or _is_getter(key) or key in ARRAY_READS):
                    continue
                if key is None and (name in PURE_BUILTINS or name in self.pure_names):
                    continue
                f = self.resolve_func(name, fn) if name else None
                if f is not None and f.pure:
                    continue
                out.append(f'{name or "a call"}()')
            elif isinstance(n, (ast.NamedExpr, ast.Lambda, ast.Yield, ast.YieldFrom, ast.Await)):
                out.append(type(n).__name__.lower())
        return out

    # -- targets

    def target(self, t: ast.expr, value: ast.expr, fn: _Func, ctx: Val, line: int) -> None:
        if isinstance(t, ast.Name) and self.bind_container(t.id, value, fn, ctx, line):
            return
        if isinstance(t, ast.Name) and isinstance(value, (ast.Tuple, ast.List)):
            scope = self.resolve(t.id, fn) or fn.key
            key = (scope, t.id)
            prev = self.aggregates.get(key)
            if prev is None or prev is value.elts:
                self.aggregates[key] = value.elts
            else:
                self.mutated.add(key)        # bound twice: no longer one constant tuple
        if isinstance(t, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) \
                and len(t.elts) == len(value.elts) and not any(isinstance(x, ast.Starred) for x in t.elts):
            for te, ve in zip(t.elts, value.elts):
                self.target(te, ve, fn, ctx, line)
            return
        v = self.expr(value, fn, ctx)
        self.target_value(t, v, fn, ctx, line)

    def bind_container(self, name: str, value: ast.expr, fn: _Func, ctx: Val, line: int) -> bool:
        """``name = array.new*(...)`` / ``array.from_items(...)`` / ``array.copy(x)`` / ``[...]`` / another container's
        name: the name is a container whose elements are followed. Returns whether it was one."""
        key = (self.resolve(name, fn) or fn.key, name)
        k = self.alias.get(key, key)
        if isinstance(value, ast.Name):
            src = self.container_of(value, fn)
            if src is None:
                return False
            if k != src:
                if k in self.containers:
                    self.add_content(src, self.content.get(k, CONST), fn)
                    self.add_content(k, self.content.get(src, CONST), fn)
                else:
                    self.alias[key] = src
                    self.changed = True
            return True
        if isinstance(value, ast.List):
            self.containers.add(k)
            self.add_content(k, join(*(self.expr(x, fn, ctx) for x in value.elts), ctx) if value.elts else CONST, fn)
            self.assign_name(name, DYN, fn, line)
            return False   # a list literal is also a tuple of values (selection by a constant index)
        if not isinstance(value, ast.Call):
            return False
        akey = _lib_key(_dotted(value.func))
        if akey is None or not akey.startswith('array.'):
            return False
        member = akey[len('array.'):]
        args = list(value.args) + [kw.value for kw in value.keywords]
        if member in ('from_items', 'from'):
            content = join(*(self.expr(a, fn, ctx) for a in args)) if args else CONST
        elif member.startswith('new'):
            if args:
                self.sink(self.expr(args[0], fn, ctx), 'compute', 'sizes an array', line)
            content = join(*(self.expr(a, fn, ctx) for a in args[1:])) if len(args) > 1 else CONST
        elif member in ('copy', 'slice'):
            src = self.container_of(args[0], fn) if args else None
            for a in args[1:]:
                self.sink(self.expr(a, fn, ctx), 'compute', 'an index', line)
            if src is None:
                if args:
                    self.sink(self.expr(args[0], fn, ctx), 'compute', f'argument of array.{member}()', line)
                content = CONST
            else:
                content = self.content.get(src, CONST)
        else:
            return False
        self.containers.add(k)
        self.add_content(k, join(content, ctx), fn)
        self.assign_name(name, DYN, fn, line)
        return True

    def array_call(self, member: str, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        """A lib ``array.*`` call on a container the pass follows."""
        args = list(e.args) + [kw.value for kw in e.keywords]
        base = args[0] if args else None
        k = self.container_of(base, fn)
        rest = args[1:]
        if member in ('push', 'unshift', 'set', 'insert', 'fill'):
            value = rest[-1] if member in ('push', 'unshift') else (rest[1] if len(rest) > 1 else None)
            if member == 'fill':
                value = rest[0] if rest else None
            for a in rest:
                if a is not value:
                    self.sink(self.expr(a, fn, ctx), 'compute', f'an index of array.{member}()', line)
            if value is not None:
                v = join(self.expr(value, fn, ctx), ctx)
                self.escape(value, fn, f'stored by array.{member}()', line)
                if k is not None:
                    self.add_content(k, v, fn)
                else:
                    self.sink(v, 'compute', f'stored by array.{member}() into a container the pass does not follow', line)
            self._impure(fn)
            return DYN
        if member in ('get', 'pop', 'shift', 'first', 'last', 'remove'):
            for a in rest:
                self.sink(self.expr(a, fn, ctx), 'compute', 'an index', line)
            if member not in ('get', 'first', 'last'):
                self._impure(fn)
            if k is not None:
                return self.read_content(k)
            v = self.expr(base, fn, ctx)
            return bump(join(v, DYN), Mode.COMPUTED) if v.labels else DYN
        if member in ('size', 'clear', 'reverse'):
            if member != 'size':
                self._impure(fn)
            if k is None and base is not None:
                self.sink(self.expr(base, fn, ctx), 'compute', f'argument of array.{member}()', line)
            return DYN
        if member == 'concat' and k is not None and len(args) > 1:
            src = self.container_of(args[1], fn)
            if src is not None:
                self.add_content(k, self.content.get(src, CONST), fn)
                self._impure(fn)
                return DYN
        # anything that reads the elements' values (sort, includes, indexof, min, join, ...): they are compute
        for a in args:
            self.escape(a, fn, f'read by array.{member}()', line)
        return self.opaque_call(f'lib.array.{member}', e, fn, ctx, line)

    def target_value(self, t: ast.expr, v: Val, fn: _Func, ctx: Val, line: int) -> None:
        if isinstance(t, ast.Name):
            self.assign_name(t.id, join(v, ctx), fn, line)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                self.target_value(e.value if isinstance(e, ast.Starred) else e, bump(v, Mode.COMPUTED), fn, ctx, line)
        else:
            self.store_target(t, join(v, ctx), fn, ctx, line)

    def store_target(self, t: ast.expr, v: Val, fn: _Func, ctx: Val, line: int) -> None:
        """A store into a subscript or an attribute: into a followed container, its elements; else no longer followed."""
        k = self.container_of(t.value, fn) if isinstance(t, ast.Subscript) else None
        if k is not None:
            self.add_content(k, v, fn)
            self.sink(self.expr(t.slice, fn, ctx), 'compute', 'index of a store', line)
            self._impure(fn)
            return
        self.sink(v, 'compute', 'stored into a container or field', line)
        self._impure(fn)
        if isinstance(t, ast.Subscript):
            self.sink(self.expr(t.slice, fn, ctx), 'compute', 'index of a store', line)
            base = t.value
            if isinstance(base, ast.Name):
                self.mutated.add((self.resolve(base.id, fn) or fn.key, base.id))
            self.expr(base, fn, ctx)
        elif isinstance(t, ast.Attribute):
            self.expr(t.value, fn, ctx)

    def iter_value(self, it: ast.expr, fn: _Func, ctx: Val, line: int) -> Val:
        """A loop's iterable: the elements flow into the target; anything sizing the loop is compute."""
        if isinstance(it, (ast.Tuple, ast.List)):
            return join(*(self.expr(e, fn, ctx) for e in it.elts)) if it.elts else CONST
        if isinstance(it, ast.Name):
            key = (self.resolve(it.id, fn) or fn.key, it.id)
            if key in self.aggregates and key not in self.mutated:
                return join(*(self.expr(e, fn, ctx) for e in self.aggregates[key]))
            k = self.container_of(it, fn)
            if k is not None:
                return self.read_content(k)
        v = self.expr(it, fn, ctx)
        self.sink(v, 'compute', 'sizes a loop', line)
        return DYN

    # -- expressions

    def read_name(self, name: str, fn: _Func) -> Val:
        scope = self.resolve(name, fn)
        if scope is None:
            return DYN if name not in ('True', 'False', 'None') else CONST
        v = self.env.get((scope, name))
        if v is None:
            # a module constant assigned to a literal reads as a constant
            return CONST if scope == '<module>' else DYN
        return v

    def expr(self, e: ast.expr | None, fn: _Func, ctx: Val) -> Val:
        if e is None:
            return CONST
        line = getattr(e, 'lineno', 0)
        if isinstance(e, ast.Constant):
            return CONST
        if isinstance(e, ast.Name):
            return self.read_name(e.id, fn)
        if isinstance(e, ast.Attribute):
            name = _dotted(e)
            if name and name.startswith('lib.'):
                entry = self.names.get(name[4:])
                if name == 'lib.na':
                    return CONST
                if entry is not None and entry.get('kind') == 'value':
                    # the engine's own qualifier rule: a ``const`` lib value (``line.style_dashed``, ``size.small``) is a
                    # constant; a simple or series one (``syminfo.mintick``, ``close``) moves with the chart
                    return CONST if lib_value_qualifier(name[4:], entry.get('ty', '')) == QUAL_CONST else DYN
                return DYN
            return self._attr_of_name(e, fn, ctx)
        if isinstance(e, ast.BinOp):
            a = self.expr(e.left, fn, ctx)
            b = self.expr(e.right, fn, ctx)
            affine = isinstance(e.op, (ast.Add, ast.Sub, ast.Mult))
            return join(_arith(a, b, affine), _arith(b, a, affine))
        if isinstance(e, ast.UnaryOp):
            v = self.expr(e.operand, fn, ctx)
            if isinstance(e.op, ast.Not):
                return bump(v, Mode.MAPPED)
            if isinstance(e.op, (ast.USub, ast.UAdd)):
                return bump(v, Mode.AFFINE)
            return bump(v, Mode.COMPUTED)
        if isinstance(e, ast.BoolOp):
            vals = [self.expr(x, fn, ctx) for x in e.values]
            return bump(join(*vals), Mode.COMPUTED)
        if isinstance(e, ast.Compare):
            vals = [self.expr(x, fn, ctx) for x in [e.left] + e.comparators]
            simple = _const_comparison(e)
            return bump(join(*vals), Mode.MAPPED if simple else Mode.COMPUTED)
        if isinstance(e, ast.IfExp):
            test = self.expr(e.test, fn, ctx)
            a = self.expr(e.body, fn, ctx)
            b = self.expr(e.orelse, fn, ctx)
            branches = join(a, b)
            simple = _const_comparison(e.test) and not branches.dyn
            return join(branches, bump(Val(test.labels, False), Mode.MAPPED if simple else Mode.COMPUTED),
                        Val((), test.dyn))
        if isinstance(e, ast.Subscript):
            return self.subscript(e, fn, ctx, line)
        if isinstance(e, ast.Call):
            return self.call(e, fn, ctx, line)
        if isinstance(e, (ast.Tuple, ast.List, ast.Set)):
            # a container built in place and handed on (not bound to a name): its elements are no longer followed
            return bump(join(*(self.expr(x, fn, ctx) for x in e.elts)), Mode.COMPUTED) if e.elts else CONST
        if isinstance(e, ast.Dict):
            vals = [self.expr(x, fn, ctx) for x in list(e.keys) + list(e.values) if x is not None]
            return bump(join(*vals), Mode.COMPUTED) if vals else CONST
        if isinstance(e, ast.JoinedStr):
            return bump(join(*(self.expr(x, fn, ctx) for x in e.values)), Mode.COMPUTED)
        if isinstance(e, ast.FormattedValue):
            return self.expr(e.value, fn, ctx)
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            for g in e.generators:
                it = self.expr(g.iter, fn, ctx)
                self.sink(it, 'compute', 'iterated by a comprehension', line)
                self.target_value(g.target, join(it, DYN), fn, ctx, line)
                for c in g.ifs:
                    self.sink(self.expr(c, fn, ctx), 'compute', 'filters a comprehension', line)
            parts = [e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]
            v = join(*(self.expr(p, fn, ctx) for p in parts))
            self.sink(v, 'compute', 'built into a comprehension', line)
            return DYN
        if isinstance(e, ast.Starred):
            return bump(self.expr(e.value, fn, ctx), Mode.COMPUTED)
        if isinstance(e, ast.NamedExpr):
            v = self.expr(e.value, fn, ctx)
            self.assign_name(e.target.id, v, fn, line)
            return v
        if isinstance(e, ast.Lambda):
            self.sink(self.expr(e.body, fn, ctx), 'compute', 'captured by a lambda', line)
            return DYN
        if isinstance(e, ast.Slice):
            return join(*(self.expr(x, fn, ctx) for x in (e.lower, e.upper, e.step)))
        # anything the pass does not model: its inputs are compute
        vals = [self.expr(c, fn, ctx) for c in ast.iter_child_nodes(e) if isinstance(c, ast.expr)]
        v = join(*vals) if vals else CONST
        self.sink(v, 'compute', f'unmodelled {type(e).__name__}', line)
        return DYN

    def _attr_of_name(self, e: ast.Attribute, fn: _Func, ctx: Val) -> Val:
        v = self.expr(e.value, fn, ctx)
        return bump(join(v, DYN), Mode.COMPUTED) if v.labels else DYN

    def subscript(self, e: ast.Subscript, fn: _Func, ctx: Val, line: int) -> Val:
        index = self.expr(e.slice, fn, ctx)
        base = e.value
        if isinstance(base, ast.Name):
            key = (self.resolve(base.id, fn) or fn.key, base.id)
            if key in self.aggregates and key not in self.mutated:
                elts = self.aggregates[key]
                # an index into a constant tuple selects one of its elements
                if isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, int) \
                        and -len(elts) <= e.slice.value < len(elts):
                    return self.expr(elts[e.slice.value], fn, ctx)
                chosen = join(*(self.expr(x, fn, ctx) for x in elts)) if elts else CONST
                return join(chosen, bump(Val(index.labels, False), Mode.COMPUTED), Val((), index.dyn))
        k = self.container_of(base, fn)
        if k is not None:
            self.sink(index, 'compute', 'an index', line)
            return self.read_content(k)
        v = self.expr(base, fn, ctx)
        mutable = isinstance(base, ast.Name) and (self.resolve(base.id, fn) or fn.key, base.id) in self.mutated
        if is_const(v) and not mutable and index.labels:
            # an index into a constant table (a module dict or tuple): a value chosen from constants
            return join(bump(Val(index.labels, False), Mode.MAPPED if not index.dyn else Mode.COMPUTED), Val((), index.dyn))
        self.sink(index, 'compute', 'an index', line)
        return bump(join(v, DYN), Mode.COMPUTED) if v.labels else DYN

    # -- calls

    def _pure_lib(self, key: str) -> bool:
        if key in IMPURE_IN_PURE:
            return False
        ns = key.split('.')[0]
        return key in PURE_LIB_FUNCTIONS or (ns in PURE_NAMESPACES and '.' in key)

    def call(self, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        name = _dotted(e.func)
        key = _lib_key(name)
        if key is not None:
            if key in ('color.new',):
                return self.color_new(e, fn, ctx, line)
            sig = self.signature(key, e)
            family = key.split('.')[0]
            if family in DRAWING_NAMESPACES or key in PLOT_FUNCTIONS:
                return self.drawing_call(key, e, sig, fn, ctx, line)
            if self._pure_lib(key):
                vals = [self.expr(a, fn, ctx) for a in e.args] + [self.expr(k.value, fn, ctx) for k in e.keywords]
                return bump(join(*vals), Mode.COMPUTED) if vals else CONST
            if key.startswith('array.'):
                return self.array_call(key[len('array.'):], e, fn, ctx, line)
            return self.opaque_call(name, e, fn, ctx, line)
        if name in PURE_BUILTINS or (name in self.pure_names and self.resolve(name, fn) in (None, '<module>')):
            if name == 'len' and e.args and (self.container_of(e.args[0], fn) or isinstance(e.args[0], ast.Name)):
                return DYN   # a count: the elements' values do not reach it
            vals = [self.expr(a, fn, ctx) for a in e.args] + [self.expr(k.value, fn, ctx) for k in e.keywords]
            return bump(join(*vals), Mode.COMPUTED) if vals else CONST
        if name == 'range':
            v = join(*(self.expr(a, fn, ctx) for a in e.args))
            self.sink(v, 'compute', 'range()', line)
            return Val((), v.dyn)
        if isinstance(e.func, ast.Attribute):
            return self.method_call(e, fn, ctx, line)
        f = self.resolve_func(name, fn) if name else None
        if f is not None:
            return self.local_call(f, e, fn, ctx, line)
        return self.opaque_call(name, e, fn, ctx, line)

    def method_call(self, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        """``x.m(...)`` on a value the script holds (not a lib function): a pure string method, a lookup in a constant
        table, or an opaque call whose receiver and arguments are compute."""
        attr = e.func.attr
        recv = self.expr(e.func.value, fn, ctx)
        args = [self.expr(a, fn, ctx) for a in e.args] + [self.expr(k.value, fn, ctx) for k in e.keywords]
        if attr in PURE_METHODS:
            return bump(join(recv, *args), Mode.COMPUTED)
        k = self.container_of(e.func.value, fn)
        if k is not None and attr in ('append', 'insert', 'extend', 'pop', 'copy'):
            self._impure(fn)
            for a, v in zip(list(e.args), args):
                self.escape(a, fn, f'stored by .{attr}()', line)
            if attr == 'append' and args:
                self.add_content(k, join(args[-1], ctx), fn)
            elif attr == 'insert' and len(args) > 1:
                self.sink(args[0], 'compute', 'an index', line)
                self.add_content(k, join(args[1], ctx), fn)
            elif attr == 'extend' and args:
                self.add_content(k, join(bump(args[0], Mode.COMPUTED), ctx), fn)
            elif attr in ('pop', 'copy'):
                for v in args:
                    self.sink(v, 'compute', 'an index', line)
                return self.read_content(k)
            return DYN
        if attr == 'get' and is_const(recv) and args:
            # a lookup in a constant table by the input: a value chosen from constants
            key = args[0]
            simple = not key.dyn
            return join(bump(Val(key.labels, False), Mode.MAPPED if simple else Mode.COMPUTED), Val((), key.dyn), *args[1:])
        self._impure(fn)
        base = e.func.value
        if isinstance(base, ast.Name):
            k = (self.resolve(base.id, fn) or fn.key, base.id)
            if k in self.aggregates:
                self.mutated.add(k)
        where = f'.{attr}()'
        self.sink(recv, 'compute', f'receiver of {where}', line)
        for v in args:
            self.sink(v, 'compute', f'argument of {where}', line)
        return DYN

    def opaque_call(self, name: str | None, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        self._impure(fn)
        for a in list(e.args) + [k.value for k in e.keywords]:
            self.escape(a, fn, f'passed to {name or "a call"}()', line)
            if isinstance(a, ast.Name):
                key = (self.resolve(a.id, fn) or fn.key, a.id)
                if key in self.aggregates:
                    self.mutated.add(key)
                    for x in self.aggregates[key]:
                        self.sink(self.expr(x, fn, ctx), 'compute', f'in a tuple passed to {name or "a call"}()', line)
            self.sink(self.expr(a, fn, ctx), 'compute', f'argument of {name or "a call"}()', line)
        if not isinstance(e.func, ast.Name) and not (name and name.startswith('lib.')):
            self.expr(e.func, fn, ctx)
        return DYN

    def signature(self, key: str, e: ast.Call) -> list[str] | None:
        entry = self.names.get(key)
        if entry is None:
            return None
        if entry.get('kind') == 'overloads':
            impls = entry['impls']
            kws = {k.arg for k in e.keywords if k.arg}
            fitting = [i['names'] for i in impls if len(e.args) <= len(i['names']) and kws <= set(i['names'])]
            if not fitting:
                return None
            # the coordinate form (x1/y1, x/y, left/top) is the one the scripts write; a chart.point form only when the
            # first argument is a chart.point call
            first = e.args[0] if e.args else None
            if isinstance(first, ast.Call) and (_dotted(first.func) or '').startswith('lib.chart.point'):
                return fitting[0]
            return fitting[-1]
        return entry.get('names')

    def drawing_call(self, key: str, e: ast.Call, sig: list[str] | None, fn: _Func, ctx: Val, line: int) -> Val:
        if not _is_look_setter(key):
            self._impure(fn)
        bound: list[tuple[str | None, ast.expr]] = []
        for i, a in enumerate(e.args):
            bound.append((sig[i] if sig and i < len(sig) else None, a))
        for k in e.keywords:
            bound.append((k.arg, k.value))
        for pname, a in bound:
            v = self.expr(a, fn, ctx)
            if pname in TEXT_PARAMS:
                self.text_sink(key, pname, a, v, fn, ctx, line)
            elif pname in LOOK_PARAMS and not (pname == 'position' and not key.startswith('table.')):
                self.sink(v, 'look', f'{key}({pname})', line, ctx)
            else:
                self.sink(v, 'compute', f'{key}({pname or "?"})', line)
        return DYN

    def text_sink(self, key: str, pname: str, a: ast.expr, v: Val, fn: _Func, ctx: Val, line: int) -> None:
        """Words on the chart: an input's own words, as the whole text or at its start (``name + " " + price``), are a
        look (pass-through text); an input that changes the words any other way changes what the drawing SAYS."""
        lead = a
        while isinstance(lead, ast.BinOp) and isinstance(lead.op, ast.Add):
            lead = lead.left
        lv = self.expr(lead, fn, ctx) if lead is not a else v
        own = {k for k, m in lv.labels if m == Mode.DIRECT}
        full = join(v, ctx)
        look = Val.of({k: Mode.DIRECT for k, m in full.labels if k in own}, False)
        rest = Val.of({k: m for k, m in full.labels if k not in own}, False)
        self.sink(look, 'look', f'{key}({pname})', line, text=True)
        self.sink(rest, 'compute', f'changes the words of {key}({pname})', line)

    def color_new(self, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        args = list(e.args)
        kw = {k.arg: k.value for k in e.keywords}
        c = args[0] if args else kw.get('color')
        t = args[1] if len(args) > 1 else kw.get('transp')
        cv = self.expr(c, fn, ctx)
        tv = self.expr(t, fn, ctx) if t is not None else CONST
        if not tv.dyn and all(m <= Mode.AFFINE for _, m in tv.labels):
            # a constant alpha, or one an input sets (``100 - opacity``): the color is still the input's own
            color = cv
        else:
            color = Val.of({k: max(m, Mode.RGB) for k, m in cv.labels}, cv.dyn)
        alpha = Val.of({k: (m if m <= Mode.AFFINE else Mode.COMPUTED) for k, m in tv.labels}, tv.dyn)
        alpha = Val.of({k: max(m, Mode.AFFINE) for k, m in alpha.labels}, alpha.dyn)
        return join(color, alpha)

    def local_call(self, f: _Func, e: ast.Call, fn: _Func, ctx: Val, line: int) -> Val:
        if not f.pure:
            self._impure(fn)
        a = f.node.args
        positional = [p.arg for p in a.posonlyargs + a.args]
        args: dict[str, Val] = {}
        extra: list[Val] = []
        for x in list(e.args) + [kw.value for kw in e.keywords]:
            self.escape(x, fn, f'passed to {f.key}()', line)
        for i, x in enumerate(e.args):
            v = self.expr(x, fn, ctx)
            if isinstance(x, ast.Starred) or i >= len(positional):
                extra.append(v)
            else:
                args[positional[i]] = v
        for k in e.keywords:
            v = self.expr(k.value, fn, ctx)
            if k.arg is None or k.arg not in f.params:
                extra.append(v)
            else:
                args[k.arg] = v
        for v in extra:
            self.sink(v, 'compute', f'unbound argument of {f.key}()', line)
        # what each parameter reaches inside the callee, carried to the inputs at this call
        result_labels: dict[str, Mode] = {}
        dyn = f.returns.dyn
        for k, m in f.returns.labels:
            if not k.startswith(f'#{f.key}#'):
                result_labels[k] = max(result_labels.get(k, Mode.DIRECT), m)
        for p, v in args.items():
            plabel = f'#{f.key}#{p}'
            for s in list(self.sinks.get(plabel, ())):
                lifted = Val.of({k: max(m, s.mode) for k, m in v.labels}, False)
                if s.kind == 'look' and s.text:
                    # words: only an input's own words stay a look through a helper
                    own = Val.of({k: m for k, m in join(lifted, ctx).labels if m == Mode.DIRECT}, False)
                    rest = Val.of({k: m for k, m in join(lifted, ctx).labels if m != Mode.DIRECT}, False)
                    self.sink(own, 'look', f'{s.where} via {f.key}()', s.line, text=True)
                    self.sink(rest, 'compute', f'changes the words of {s.where} via {f.key}()', line)
                    continue
                self.sink(lifted, s.kind, f'{s.where} via {f.key}()', s.line if s.kind == 'look' else line,
                          ctx if s.kind == 'look' else CONST)
            pm = dict(f.returns.labels).get(plabel)
            if pm is not None:
                for k, m in v.labels:
                    result_labels[k] = max(result_labels.get(k, Mode.DIRECT), max(m, pm))
                dyn = dyn or v.dyn
        return Val.of(result_labels, dyn)


# ---- helpers ---------------------------------------------------------------------------------------------------------

def _arith(a: Val, b: Val, affine: bool) -> Val:
    """``a`` combined with ``b``: an input moved by a constant stays a reference (AFFINE), anything else is COMPUTED."""
    floor = Mode.AFFINE if affine and is_const(b) else Mode.COMPUTED
    return Val.of({k: max(m, floor) if m <= Mode.AFFINE else Mode.COMPUTED for k, m in a.labels}, a.dyn)


def _dotted(node: ast.expr) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return '.'.join(reversed(parts))
    return None


def _lib_key(name: str | None) -> str | None:
    if name and name.startswith('lib.'):
        return name[4:]
    return None


def _is_look_setter(key: str) -> bool:
    family, _, member = key.partition('.')
    if family not in DRAWING_NAMESPACES or not member.startswith(('set_', 'cell_set_')):
        return False
    prop = member[len('cell_set_'):] if member.startswith('cell_set_') else member[len('set_'):]
    return prop in LOOK_PARAMS or prop in ('textsize', 'textcolor', 'textalign', 'text_size')


def _is_getter(key: str) -> bool:
    family, _, member = key.partition('.')
    return family in DRAWING_NAMESPACES and member.startswith('get_')


def _is_input_call(node: ast.Call) -> bool:
    name = _dotted(node.func) or ''
    return name in ('lib.input', 'input') or name.startswith(('lib.input.', 'input.'))


def _is_entry(f: ast.FunctionDef) -> bool:
    for d in f.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        name = _dotted(target) or ''
        if name.endswith(('script.indicator', 'script.strategy', 'script.library')):
            return True
    return False


def _const_comparison(e: ast.expr) -> bool:
    """A test that compares one value with constants only (``s == "XS"``, ``s in ("A", "B")``, ``not flag``, ``flag``)."""
    if isinstance(e, ast.Name):
        return True
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
        return _const_comparison(e.operand)
    if isinstance(e, ast.Compare):
        sides = [e.left] + e.comparators
        names = [s for s in sides if not _literal(s)]
        return len(names) == 1 and isinstance(names[0], ast.Name)
    return False


def _literal(e: ast.expr) -> bool:
    if isinstance(e, ast.Constant):
        return True
    if isinstance(e, (ast.Tuple, ast.List, ast.Set)):
        return all(_literal(x) for x in e.elts)
    return False


def _const_pattern(p: ast.pattern) -> bool:
    if isinstance(p, (ast.MatchValue, ast.MatchSingleton)):
        return True
    if isinstance(p, ast.MatchAs):
        return p.pattern is None or _const_pattern(p.pattern)
    if isinstance(p, ast.MatchOr):
        return all(_const_pattern(x) for x in p.patterns)
    return False


def _walk_no_defs(node: ast.AST) -> Iterable[ast.AST]:
    """``node`` and its descendants, entering no nested function body (the defs themselves are yielded)."""
    yield node
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    for c in ast.iter_child_nodes(node):
        yield from _walk_no_defs(c)


def _walk_no_defs_body(body: list[ast.stmt]) -> Iterable[ast.AST]:
    for s in body:
        yield from _walk_no_defs(s)


def _assigned_names(node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        out.append(node.id)
    elif isinstance(node, ast.MatchAs) and node.name:
        out.append(node.name)
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        out.extend((a.asname or a.name).split('.')[0] for a in node.names)
    return out


# ---- entry points ----------------------------------------------------------------------------------------------------

def classify_module(module: ast.Module) -> list[InputVerdict]:
    """Classify the inputs of an import-normalized script module."""
    a = _Analysis(module)
    a.run()
    return a.verdicts()


def classify_source(source: str) -> list[InputVerdict]:
    """Classify the inputs of a script's source as written: one verdict per ``input.*`` parameter of its entry."""
    module = ImportNormalizerTransformer().visit(ast.parse(source))
    return classify_module(module)
