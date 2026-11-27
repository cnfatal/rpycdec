"""Read and write Ren'Py ``persistent`` files.

A persistent file is ``zlib(pickle(Persistent))`` with no signature. The
pickled class keeps its ``renpy.persistent.Persistent`` identity through
:mod:`rpycdec.state` stubs, so patched files still deserialize in the game.
"""

import zlib
from pathlib import Path
from typing import Any

from rpycdec.state import (
    apply_assignments,
    class_name,
    dump_state,
    format_path,
    get_path,
    load_state,
    parse_path,
    query_rows,
    state_size,
)


class PersistentFormatError(ValueError):
    """Raised when a file is not a zlib-compressed Ren'Py persistent pickle."""


def is_persistent(data: bytes) -> bool:
    return len(data) > 2 and data[0] == 0x78 and data[1] in (0x01, 0x5E, 0x9C, 0xDA)


def load_persistent_bytes(data: bytes) -> Any:
    if not is_persistent(data):
        raise PersistentFormatError("not a zlib-compressed persistent file")
    try:
        return load_state(zlib.decompress(data))
    except zlib.error as exc:
        raise PersistentFormatError(f"invalid zlib stream: {exc}") from exc


def load_persistent(path: str | Path) -> Any:
    return load_persistent_bytes(Path(path).read_bytes())


def dump_persistent_bytes(obj: Any) -> bytes:
    return zlib.compress(dump_state(obj), 9)


def save_persistent(obj: Any, path: str | Path, backup: bool = True) -> None:
    path = Path(path)
    data = dump_persistent_bytes(obj)
    if backup and path.exists():
        backup_path = path.with_name(path.name + ".bak")
        backup_path.write_bytes(path.read_bytes())
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def persistent_summary(path: str | Path) -> dict[str, Any]:
    """Describe a persistent file without printing it."""
    path = Path(path)
    obj = load_persistent(path)
    return {
        "path": str(path),
        "size": path.stat().st_size,
        "class": class_name(obj),
        "keys": state_size(obj),
    }


def list_persistent(
    path: str | Path,
    expression: str | None = None,
    query: str | None = None,
    include_values: bool = False,
    regex: bool = False,
    limit: int | None = None,
    depth: int | None = None,
) -> list[tuple[str, str]]:
    """Return ``(path, summary)`` rows under *expression*."""
    return query_rows(
        load_persistent(path),
        expression=expression,
        query=query,
        include_values=include_values,
        regex=regex,
        limit=limit,
        depth=depth,
    )


def get_persistent(path: str | Path, expression: str) -> tuple[str, Any]:
    """Resolve one concrete path inside a persistent file."""
    parts = parse_path(expression)
    return format_path(parts), get_path(load_persistent(path), parts)


def set_persistent(
    path: str | Path, assignments: list[str], output: str | None = None
) -> list[tuple[str, str, str]]:
    """Apply ``PATH=JSON`` assignments and write the result back."""
    obj = load_persistent(path)
    changes = apply_assignments(obj, assignments)
    if output:
        Path(output).write_bytes(dump_persistent_bytes(obj))
    else:
        save_persistent(obj, path)
    return changes
