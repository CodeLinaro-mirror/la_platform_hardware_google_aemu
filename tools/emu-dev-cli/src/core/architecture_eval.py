# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Pure zero-I/O restricted AST evaluator for policy literals and markers."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Set as AbstractSet
from types import MappingProxyType
from typing import Any, Final

from core.architecture_types import (
    LayerImportPolicy,
    ModulePolicyMarkers,
)

__PURE_ZERO_IO__: Final[bool] = True

_POLICY_CALL_DISPATCH: Final[frozenset[str]] = frozenset({
    "LayerImportPolicy",
    "MappingProxyType",
    "frozenset",
    "tuple",
})

_MARKER_NAMES: Final[frozenset[str]] = frozenset({
    "__FORBIDDEN_DOTTED_IMPORTS__",
    "__GATE_CLOSURE_ENTRYPOINT__",
    "__PURE_ZERO_IO__",
})


def _call_target_name(func: ast.AST) -> str | None:
    """Returns the allowlisted constructor name for a policy `ast.Call`."""
    if isinstance(func, ast.Name) and func.id in _POLICY_CALL_DISPATCH:
        return func.id
    if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and
            func.value.id == "types" and func.attr == "MappingProxyType"):
        return "MappingProxyType"
    return None


def _eval_policy_call(
    node: ast.Call,
    env: Mapping[str, Any],
) -> Any:
    """Evaluates an allowlisted pure literal constructor call."""
    target = _call_target_name(node.func)
    if target is None:
        expr = ast.unparse(node.func)
        raise ValueError(f"Unsupported policy call {expr!r} at line "
                         f"{getattr(node, 'lineno', 0)}; allowed constructors: "
                         f"{sorted(_POLICY_CALL_DISPATCH)}")
    if any(isinstance(arg, ast.Starred) for arg in node.args):
        raise ValueError(
            f"Starred arguments are forbidden in {target}() policy literal "
            f"at line {getattr(node, 'lineno', 0)}")
    if any(kw.arg is None for kw in node.keywords):
        raise ValueError(
            f"**kwargs unpacking is forbidden in {target}() policy literal "
            f"at line {getattr(node, 'lineno', 0)}")

    if target in ("frozenset", "tuple"):
        if node.keywords or len(node.args) > 1:
            raise ValueError(
                f"{target}() accepts at most 1 positional arg and 0 keyword "
                f"args, got {len(node.args)} positional and "
                f"{len(node.keywords)} keyword")
        if not node.args:
            return frozenset() if target == "frozenset" else ()
        inner = eval_pure_policy_ast(node.args[0], env=env)
        if isinstance(inner, (str, bytes, Mapping)):
            raise ValueError(f"{target}() requires a list/tuple/set literal, "
                             f"got {type(inner).__name__}")
        if not isinstance(inner, (list, tuple, set, frozenset)):
            raise ValueError(f"{target}() requires an iterable literal, "
                             f"got {type(inner).__name__}")
        return frozenset(inner) if target == "frozenset" else tuple(inner)

    if target == "MappingProxyType":
        if node.keywords or len(node.args) != 1:
            raise ValueError(
                f"MappingProxyType() expects 1 dict arg and 0 keyword args, "
                f"got {len(node.args)} positional and {len(node.keywords)} "
                "keyword")
        inner = eval_pure_policy_ast(node.args[0], env=env)
        if not isinstance(inner, Mapping):
            raise ValueError(f"MappingProxyType() argument must be a mapping, "
                             f"got {type(inner).__name__}")
        return MappingProxyType(dict(inner))

    args = [eval_pure_policy_ast(arg, env=env) for arg in node.args]
    kwargs = {
        kw.arg: eval_pure_policy_ast(kw.value, env=env)
        for kw in node.keywords
        if kw.arg is not None
    }
    return LayerImportPolicy(*args, **kwargs)


def eval_pure_policy_ast(
    node: ast.AST,
    *,
    env: Mapping[str, Any] | None = None,
) -> Any:
    """Deterministically evaluates a restricted literal policy AST node.

    Supports scalar constants, unary +/- numbers, tuple/list/set/dict literals,
    previously bound policy symbols from `env`, and closed pure constructors
    (`frozenset`, `tuple`, `MappingProxyType`, `LayerImportPolicy`). Rejects
    dynamic expressions, unions, comprehensions, and arbitrary calls.
    """
    symbols = env if env is not None else MappingProxyType({})
    if isinstance(node, ast.Constant):
        if isinstance(node.value,
                      (str, int, float, bool)) or (node.value is None):
            return node.value
        raise ValueError(f"Unsupported constant type: {type(node.value)}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op,
                                                    (ast.UAdd, ast.USub)):
        operand = eval_pure_policy_ast(node.operand, env=symbols)
        if isinstance(operand, bool) or not isinstance(operand, (int, float)):
            raise ValueError(f"Unary +/- requires a numeric literal, "
                             f"got {type(operand).__name__}")
        return operand if isinstance(node.op, ast.UAdd) else -operand
    if isinstance(node, ast.Tuple):
        return tuple(eval_pure_policy_ast(e, env=symbols) for e in node.elts)
    if isinstance(node, ast.List):
        return [eval_pure_policy_ast(e, env=symbols) for e in node.elts]
    if isinstance(node, ast.Set):
        return {eval_pure_policy_ast(e, env=symbols) for e in node.elts}
    if isinstance(node, ast.Dict):
        result: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                raise ValueError("Dict unpacking is forbidden in policy AST")
            key = eval_pure_policy_ast(k_node, env=symbols)
            result[key] = eval_pure_policy_ast(v_node, env=symbols)
        return result
    if isinstance(node, ast.Name):
        if node.id in symbols:
            return symbols[node.id]
        raise ValueError(f"Unknown policy symbol reference: {node.id!r}")
    if isinstance(node, ast.Call):
        return _eval_policy_call(node, symbols)
    raise ValueError(f"Unsupported AST node {type(node).__name__} at line "
                     f"{getattr(node, 'lineno', 0)}")


def _is_policy_binding_name(name: str) -> bool:
    return name in _MARKER_NAMES or (name.isupper() and
                                     not name.startswith("_"))


def _single_target_assignment(
        stmt: ast.stmt) -> tuple[str | None, ast.AST | None]:
    """Extracts `(name, value_node)` for single-target Assign/AnnAssign."""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        if isinstance(stmt.targets[0], ast.Name):
            return stmt.targets[0].id, stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.simple:
        if isinstance(stmt.target, ast.Name) and stmt.value is not None:
            return stmt.target.id, stmt.value
    return None, None


def _eval_named_binding(
    value_node: ast.AST,
    filename: str,
    lineno: int,
    name: str,
    *,
    env: Mapping[str, Any] | None = None,
) -> Any:
    """Evaluates a named literal binding with `{filename}:L{line}:{name}:`."""
    try:
        return eval_pure_policy_ast(value_node, env=env)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{filename}:L{lineno}:{name}: {exc}") from exc


def _require_str_items(
    val: Any,
    filename: str,
    lineno: int,
    name: str,
) -> tuple[str, ...]:
    """Validates a sequence/set literal whose elements are all `str`."""
    if not isinstance(val, (tuple, list, frozenset, set)):
        raise ValueError(
            f"{filename}:L{lineno}:{name}: must be a sequence or set of str, "
            f"got {type(val).__name__}")
    items: list[str] = []
    for elem in val:
        if not isinstance(elem, str):
            raise ValueError(
                f"{filename}:L{lineno}:{name}: elements must be str, "
                f"got {type(elem).__name__}")
        items.append(elem)
    return tuple(items)


def extract_literal_ratchet_spec(
    source_text: str,
    filename: str = "<memory>",
    *,
    target_names: AbstractSet[str] | None = None,
) -> Mapping[str, Any]:
    """Extracts top-level literal policy assignments from `source_text`.

    Handles both `ast.Assign` and `ast.AnnAssign` (`Final[...]`). Earlier
    literal bindings remain available via `env` so later rows such as
    `excluded_exact_paths=LEGACY_UNRATCHETED_LIB_MODULES` resolve without code
    execution.
    """
    tree = ast.parse(source_text, filename=filename)
    extracted: dict[str, Any] = {}
    env: dict[str, Any] = {}
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name is None or value_node is None:
            continue
        is_target = (name in target_names if target_names is not None else
                     _is_policy_binding_name(name))
        if not is_target and not _is_policy_binding_name(name):
            continue
        try:
            evaluated = _eval_named_binding(value_node,
                                            filename,
                                            stmt.lineno,
                                            name,
                                            env=env)
        except ValueError:
            if is_target:
                raise
            continue
        env[name] = evaluated
        if is_target:
            extracted[name] = evaluated
    return MappingProxyType(extracted)


def extract_module_policy_markers(
    tree: ast.Module,
    filename: str = "<memory>",
) -> ModulePolicyMarkers:
    """Extracts declarative policy marker constants from top-level AST."""
    pure_zero_io = False
    gate_entry = False
    forbidden_dotted: tuple[str, ...] = ()
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name is None or value_node is None:
            continue
        if name == "__PURE_ZERO_IO__":
            val = _eval_named_binding(value_node, filename, stmt.lineno, name)
            if not isinstance(val, bool):
                raise ValueError(
                    f"{filename}:L{stmt.lineno}: __PURE_ZERO_IO__ must be "
                    f"bool, got {type(val).__name__}")
            pure_zero_io = val
        elif name == "__GATE_CLOSURE_ENTRYPOINT__":
            val = _eval_named_binding(value_node, filename, stmt.lineno, name)
            if not isinstance(val, bool):
                raise ValueError(
                    f"{filename}:L{stmt.lineno}: __GATE_CLOSURE_ENTRYPOINT__ "
                    f"must be bool, got {type(val).__name__}")
            gate_entry = val
        elif name == "__FORBIDDEN_DOTTED_IMPORTS__":
            val = _eval_named_binding(value_node, filename, stmt.lineno, name)
            items = _require_str_items(val, filename, stmt.lineno, name)
            forbidden_dotted = tuple(sorted(items))
    return ModulePolicyMarkers(
        pure_zero_io=pure_zero_io,
        gate_closure_entrypoint=gate_entry,
        forbidden_dotted_imports=forbidden_dotted,
    )


def extract_package_all_exports(
    source: str,
    rel_path: str = "<memory>",
) -> frozenset[str]:
    """Extracts literal `__all__` export names from a package `__init__.py`."""
    tree = ast.parse(source, filename=rel_path)
    for stmt in tree.body:
        name, value_node = _single_target_assignment(stmt)
        if name == "__all__" and value_node is not None:
            val = _eval_named_binding(value_node, rel_path, stmt.lineno, name)
            return frozenset(
                _require_str_items(val, rel_path, stmt.lineno, name))
    return frozenset()
