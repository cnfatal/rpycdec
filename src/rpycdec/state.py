"""Pickled state trees shared by save files and persistent data.

Both containers ultimately hold a Ren'Py pickle. We only need to inspect and
edit the data, so unknown classes load as stubs that remember their original
``module.name`` and pickle back under that name with the same BUILD state.

Paths use a small JSONPath subset shared by ``get``/``set``/``list``::

    $.store.money
    store.book[0].title
    store['odd key']        store["odd key"]
    $.store.*               store[*]

A bare ``*`` is a wildcard; quote it (``store['*']``) to address a literal key.
"""

from __future__ import annotations

import ast
import io
import pickle
import re
import sys
import types
from collections.abc import Iterator
from typing import Any

_STUB_CLASSES: dict[tuple[str, str], type] = {}

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _Wildcard:
    """Marker for a ``*`` path step."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "*"


WILDCARD = _Wildcard()


class _Stub:
    """Opaque stand-in that preserves a class identity and its pickle state."""

    def __new__(cls, *args: Any, **kwargs: Any) -> "_Stub":
        obj = object.__new__(cls)
        obj._state = None
        obj._items = None
        return obj

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def __setstate__(self, state: Any) -> None:
        self._state = state

    def __getstate__(self) -> Any:
        return self._state

    def __setitem__(self, key: Any, value: Any) -> None:
        if not isinstance(self._state, dict):
            self._state = {}
        self._state[key] = value

    def __getitem__(self, key: Any) -> Any:
        if not isinstance(self._state, dict) or key not in self._state:
            raise KeyError(key)
        return self._state[key]

    def append(self, item: Any) -> None:
        if self._items is None:
            self._items = []
        self._items.append(item)

    def __repr__(self) -> str:
        cls = type(self)
        return f"<{cls.__module__}.{cls.__qualname__}>"


def _stub_class(module: str, name: str) -> type:
    key = (module, name)
    cls = _STUB_CLASSES.get(key)
    if cls is None:
        cls = type(
            name,
            (_Stub,),
            {
                "__module__": module,
                "__qualname__": name,
                "_rpyc_module": module,
                "_rpyc_name": name,
            },
        )
        holder = sys.modules.get(module)
        if holder is None:
            holder = types.ModuleType(module)
            sys.modules[module] = holder
        setattr(holder, name, cls)
        _STUB_CLASSES[key] = cls
    return cls


class _Deferred:
    """A ``getattr`` the pickle wanted to evaluate; re-emitted verbatim.

    Ren'Py pickles some callbacks as ``getattr(obj, "name")``. The real class
    is unavailable here, so the call is kept unevaluated: it stands in for the
    attribute while the tree is inspected and pickles back to the same stream.
    """

    __slots__ = ("obj", "name")

    def __init__(self, obj: Any, name: str) -> None:
        self.obj = obj
        self.name = name

    def __reduce__(self) -> tuple:
        return (getattr, (self.obj, self.name))

    def __repr__(self) -> str:
        return f"<getattr {self.name!r}>"


def _deferred_getattr(obj: Any, name: str) -> _Deferred:
    return _Deferred(obj, name)


class StateUnpickler(pickle.Unpickler):
    """Load a pickle, turning unknown classes into identity-preserving stubs."""

    def find_class(self, module: str, name: str) -> Any:
        if module in ("builtins", "__builtin__"):
            if name == "getattr":
                return _deferred_getattr
            return super().find_class("builtins", name)
        return _stub_class(module, name)


def load_state(data: bytes) -> Any:
    return StateUnpickler(io.BytesIO(data)).load()


def dump_state(obj: Any) -> bytes:
    return pickle.dumps(obj, protocol=2)


def _unquote(token: str) -> str:
    body = token[1:-1]
    out = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            out.append(body[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _bracket_end(text: str, start: int) -> int:
    """Return the index of the ``]`` closing the bracket at *start*."""
    index = start + 1
    quote = ""
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "]":
            return index
        index += 1
    raise ValueError(f"unterminated index in path: {text!r}")


def _bracket_key(token: str, text: str) -> Any:
    """Turn a bracketed token into a path part.

    ``[0]`` and ``['x']`` are the common cases; anything else is read as a
    Python literal so keys like ``('black',)`` survive a ``list`` round trip.
    """
    if token[0] in "'\"" and token[-1] == token[0]:
        return _unquote(token)
    try:
        return int(token)
    except ValueError:
        pass
    try:
        value = ast.literal_eval(token)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(
            f"invalid index {token!r} in {text!r}; quote string keys, e.g. ['my key']"
        ) from exc
    if isinstance(value, (list, dict, set)):
        raise ValueError(f"unhashable key {token!r} in {text!r}")
    return value


def parse_path(text: str) -> list[Any]:
    """Parse a JSONPath subset into path parts.

    ``"$.store.book[0]['x y']"`` becomes ``["store", "book", 0, "x y"]``.
    An empty path or a lone ``$`` addresses the root and yields ``[]``.
    """
    parts: list[Any] = []
    index = 1 if text.startswith("$") else 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == ".":
            if index + 1 >= length or text[index + 1] == ".":
                raise ValueError(f"empty key in path: {text!r}")
            index += 1
            continue
        if char == "[":
            end = _bracket_end(text, index)
            token = text[index + 1 : end].strip()
            if not token:
                raise ValueError(f"empty index in path: {text!r}")
            if token in ("*", "?*"):
                parts.append(WILDCARD)
            else:
                parts.append(_bracket_key(token, text))
            index = end + 1
            continue
        end = index
        while end < length and text[end] not in ".[":
            end += 1
        token = text[index:end]
        if not token:
            raise ValueError(f"empty key in path: {text!r}")
        parts.append(WILDCARD if token == "*" else token)
        index = end
    return parts


def format_path(parts: list[Any]) -> str:
    out = ""
    for part in parts:
        if part is WILDCARD:
            out += ".*" if out else "*"
        elif isinstance(part, int):
            out += f"[{part}]"
        elif isinstance(part, str) and _IDENTIFIER.fullmatch(part):
            out += ("." if out else "") + part
        else:
            out += f"[{part!r}]"
    return out


def _state_mapping(obj: Any) -> dict | None:
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, _Stub) and isinstance(obj._state, dict):
        return obj._state
    return None


def _state_sequence(obj: Any) -> list | None:
    if isinstance(obj, (list, tuple)):
        return list(obj)
    if isinstance(obj, _Stub) and isinstance(obj._state, list):
        return obj._state
    return None


def state_keys(obj: Any) -> list:
    mapping = _state_mapping(obj)
    if mapping is not None:
        return list(mapping)
    sequence = _state_sequence(obj)
    if sequence is not None:
        return list(range(len(sequence)))
    return []


def state_size(obj: Any) -> int:
    return len(state_keys(obj))


def state_get(obj: Any, key: Any) -> Any:
    mapping = _state_mapping(obj)
    if mapping is not None and key in mapping:
        return mapping[key]
    sequence = _state_sequence(obj)
    if sequence is not None and isinstance(key, int) and 0 <= key < len(sequence):
        return sequence[key]
    raise KeyError(key)


def state_set(obj: Any, key: Any, value: Any) -> None:
    mapping = _state_mapping(obj)
    if mapping is not None:
        mapping[key] = value
        if isinstance(obj, _Stub):
            obj._state = mapping
        return
    sequence = _state_sequence(obj)
    if sequence is not None and isinstance(obj, list) and isinstance(key, int):
        obj[key] = value
        return
    raise KeyError(key)


def get_path(root: Any, parts: list[Any]) -> Any:
    """Resolve a concrete path (no wildcards) to a single value."""
    current = root
    for part in parts:
        if part is WILDCARD:
            raise ValueError("wildcards are not allowed here")
        current = state_get(current, part)
    return current


def expand(root: Any, parts: list[Any]) -> list[tuple[list[Any], Any]]:
    """Resolve a path, fanning wildcards out into ``(parts, value)`` pairs."""
    nodes: list[tuple[list[Any], Any]] = [([], root)]
    for part in parts:
        found: list[tuple[list[Any], Any]] = []
        for prefix, node in nodes:
            if part is WILDCARD:
                for key in state_keys(node):
                    found.append((prefix + [key], state_get(node, key)))
            else:
                found.append((prefix + [part], state_get(node, part)))
        nodes = found
    return nodes


def set_path(root: Any, parts: list[Any], value: Any) -> tuple[Any, bool]:
    if not parts:
        raise ValueError("cannot replace the root object")
    if WILDCARD in parts:
        raise ValueError("wildcards are not allowed in assignment paths")
    parent = get_path(root, parts[:-1])
    last = parts[-1]
    exists = last in state_keys(parent)
    old = state_get(parent, last) if exists else None
    state_set(parent, last, value)
    return old, exists


def class_name(obj: Any) -> str:
    cls = type(obj)
    module = getattr(cls, "_rpyc_module", cls.__module__)
    return f"{module}.{getattr(cls, '_rpyc_name', cls.__name__)}"


def summarize(value: Any, width: int = 48) -> str:
    if isinstance(value, _Stub):
        module = getattr(type(value), "_rpyc_module", type(value).__module__)
        name = getattr(type(value), "_rpyc_name", type(value).__name__)
        return f"<{module}.{name}>({state_size(value)})"
    if isinstance(value, bool) or value is None:
        return repr(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        text = value.replace("\n", "\\n")
        return repr(text if len(text) <= width else text[: width - 3] + "...")
    if isinstance(value, bytes):
        return f"bytes({len(value)}) {value[:12].hex()}"
    if isinstance(value, dict):
        sample = ", ".join(repr(k) for k in list(value)[:3])
        return f"dict({len(value)}) {{{sample}}}"
    if isinstance(value, (list, tuple)):
        return f"{type(value).__name__}({len(value)})"
    if isinstance(value, (set, frozenset)):
        return f"{type(value).__name__}({len(value)})"
    module = getattr(type(value), "_rpyc_module", type(value).__module__)
    name = getattr(type(value), "_rpyc_name", type(value).__name__)
    return f"<{module}.{name}>"


_MAX_DEPTH = 12
_MAX_ENTRIES = 20000


def walk(
    root: Any,
    base: list[Any] | None = None,
    max_depth: int = _MAX_DEPTH,
    max_entries: int = _MAX_ENTRIES,
) -> Iterator[tuple[str, Any]]:
    """Yield ``(path, value)`` pairs under *root*, with *base* as its path."""
    start = list(base or [])
    seen: set[int] = set()
    count = 0
    stack: list[tuple[Any, list[Any], int]] = [(root, start, 0)]
    while stack and count < max_entries:
        node, parts, depth = stack.pop()
        yield format_path(parts), node
        count += 1
        if depth >= max_depth:
            continue

        mapping = _state_mapping(node)
        sequence = _state_sequence(node)
        if mapping is not None:
            children = [(key, state_get(node, key)) for key in state_keys(node)]
        elif isinstance(node, (set, frozenset)):
            children = list(enumerate(node))
        elif sequence is not None:
            children = list(enumerate(sequence))
        else:
            continue

        marker = id(node)
        if marker in seen:
            continue
        seen.add(marker)
        for key, value in reversed(children):
            stack.append((value, parts + [key], depth + 1))


def matches(
    path: str, value: Any, query: str, include_values: bool, regex: bool
) -> bool:
    haystacks = [path]
    if include_values:
        haystacks.append(summarize(value))
    if regex:
        pattern = re.compile(query, re.IGNORECASE)
        return any(pattern.search(item) for item in haystacks)
    needle = query.casefold()
    return any(needle in item.casefold() for item in haystacks)


def query_rows(
    root: Any,
    expression: str | None = None,
    query: str | None = None,
    include_values: bool = False,
    regex: bool = False,
    limit: int | None = None,
    depth: int | None = None,
) -> list[tuple[str, str]]:
    """Return ``(path, summary)`` rows for *root*, optionally filtered.

    *expression* selects a subtree (and may use wildcards); *query* then greps
    the resulting paths. The root row itself is never emitted.
    """
    base = parse_path(expression or "")
    rows: list[tuple[str, str]] = []
    for parts, node in expand(root, base):
        for item_path, value in walk(
            node, base=parts, max_depth=depth if depth is not None else _MAX_DEPTH
        ):
            if not item_path:
                continue
            if query and not matches(item_path, value, query, include_values, regex):
                continue
            rows.append((item_path, summarize(value)))
            if limit is not None and len(rows) >= limit:
                return rows
    return rows


def apply_assignments(root: Any, assignments: list[str]) -> list[tuple[str, str, str]]:
    """Apply ``PATH=JSON`` strings; returns ``(path, old, new)`` summaries."""
    import json

    changes = []
    for assignment in assignments:
        if "=" not in assignment:
            raise ValueError(f"expected PATH=VALUE, got {assignment!r}")
        raw_path, raw_value = assignment.split("=", 1)
        parts = parse_path(raw_path)
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON value for {raw_path}: {exc}") from exc
        old, _ = set_path(root, parts, value)
        changes.append((format_path(parts), summarize(old), summarize(value)))
    return changes
