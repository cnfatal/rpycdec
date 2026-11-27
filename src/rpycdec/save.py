"""Inspect and patch Ren'Py ``.save`` files.

A save is a ZIP holding a pickled ``(roots, log)`` tuple plus a screenshot and
metadata. Patching rewrites only the ``log`` entry and, when a key is supplied,
regenerates the ECDSA signatures.
"""

import base64
import json
import os
import shutil
import zipfile
from typing import Any

from rpycdec.state import (
    apply_assignments,
    dump_state,
    format_path,
    get_path,
    load_state,
    parse_path,
    query_rows,
)


def load_save_zip(file_path: str) -> dict:
    """Load the components of a save file; absent entries become ``None``."""
    with zipfile.ZipFile(file_path, "r") as zf:
        result = {
            "screenshot": None,
            "extra_info": None,
            "json": None,
            "renpy_version": None,
            "log": b"",
            "signatures": None,
        }
        names = zf.namelist()
        if "screenshot.png" in names:
            result["screenshot"] = zf.read("screenshot.png")
        if "extra_info" in names:
            result["extra_info"] = zf.read("extra_info").decode("utf-8")
        if "json" in names:
            result["json"] = json.loads(zf.read("json").decode("utf-8"))
        if "renpy_version" in names:
            result["renpy_version"] = zf.read("renpy_version").decode("utf-8")
        if "log" in names:
            result["log"] = zf.read("log")
        if "signatures" in names:
            result["signatures"] = zf.read("signatures").decode("utf-8")
        return result


def parse_save_log(log_data: bytes) -> tuple[Any, Any]:
    obj = load_state(log_data)
    if not isinstance(obj, tuple) or len(obj) != 2:
        raise ValueError("save log is not a (roots, log) tuple")
    return obj[0], obj[1]


def serialize_save_log(roots: Any, log: Any) -> bytes:
    return dump_state((roots, log))


def save_summary(file_path: str) -> dict[str, Any]:
    data = load_save_zip(file_path)
    roots, log = parse_save_log(data["log"])
    return {
        "path": file_path,
        "size": os.path.getsize(file_path),
        "signed": bool(data["signatures"]),
        "roots": len(roots) if hasattr(roots, "__len__") else 0,
        "log": len(log) if hasattr(log, "__len__") else 0,
        "renpy_version": data["renpy_version"] or "",
        "extra_info": data["extra_info"] or "",
    }


def list_save(
    file_path: str,
    expression: str | None = None,
    query: str | None = None,
    include_values: bool = False,
    regex: bool = False,
    limit: int | None = None,
    depth: int | None = None,
) -> list[tuple[str, str]]:
    """Return ``(path, summary)`` rows under *expression* in a save's roots."""
    data = load_save_zip(file_path)
    roots, _ = parse_save_log(data["log"])
    return query_rows(
        roots,
        expression=expression,
        query=query,
        include_values=include_values,
        regex=regex,
        limit=limit,
        depth=depth,
    )


def get_save(file_path: str, expression: str) -> tuple[str, Any]:
    """Resolve one concrete path in a save's roots."""
    data = load_save_zip(file_path)
    roots, _ = parse_save_log(data["log"])
    parts = parse_path(expression)
    return format_path(parts), get_path(roots, parts)


def set_save(
    file_path: str,
    assignments: list[str],
    key_file: str | None = None,
    output: str | None = None,
) -> list[tuple[str, str, str]]:
    """Patch ``roots`` in place (or into *output*) and rewrite the save ZIP."""
    data = load_save_zip(file_path)
    roots, log = parse_save_log(data["log"])
    changes = apply_assignments(roots, assignments)

    new_log = serialize_save_log(roots, log)
    signatures = data["signatures"]
    if key_file:
        signatures = sign_data(new_log, key_file)

    destination = output or file_path
    if destination == file_path:
        shutil.copyfile(file_path, file_path + ".bak")

    temporary = destination + ".tmp"
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("log", new_log)
        if signatures is not None:
            zf.writestr("signatures", signatures.encode("utf-8"))
        if data["screenshot"] is not None:
            zf.writestr("screenshot.png", data["screenshot"])
        if data["extra_info"] is not None:
            zf.writestr("extra_info", data["extra_info"].encode("utf-8"))
        if data["json"] is not None:
            zf.writestr("json", json.dumps(data["json"]).encode("utf-8"))
        if data["renpy_version"] is not None:
            zf.writestr("renpy_version", data["renpy_version"].encode("utf-8"))
    os.replace(temporary, destination)
    return changes


def sign_data(log_data: bytes, key_file: str) -> str:
    """Sign log data with the ECDSA keys in a ``security_keys.txt`` file."""
    try:
        import ecdsa
    except ImportError:
        raise ImportError(
            "ecdsa library required for signing. Install with: pip install ecdsa"
        )

    def encode_line(kind: str, key: bytes, sig: bytes = b"") -> str:
        key_b64 = base64.b64encode(key).decode("ascii")
        if sig:
            sig_b64 = base64.b64encode(sig).decode("ascii")
            return f"{kind} {key_b64} {sig_b64}\n"
        return f"{kind} {key_b64}\n"

    def decode_line(line: str) -> tuple[str, bytes, bytes]:
        parts = line.strip().split()
        if len(parts) < 2:
            return "", b"", b""
        kind = parts[0]
        key = base64.b64decode(parts[1])
        sig = base64.b64decode(parts[2]) if len(parts) > 2 else b""
        return kind, key, sig

    signatures = ""
    with open(key_file, "r") as f:
        for line in f:
            kind, key_der, _ = decode_line(line)
            if kind == "signing-key":
                try:
                    sk = ecdsa.SigningKey.from_der(key_der)
                    if sk is not None and sk.verifying_key is not None:
                        sig = sk.sign(log_data)
                        signatures += encode_line(
                            "signature", sk.verifying_key.to_der(), sig
                        )
                except Exception as exc:  # noqa: BLE001
                    print(f"Warning: Failed to sign with key: {exc}")
    return signatures


def generate_new_key(key_file: str) -> str:
    """Generate a new ECDSA signing key in ``security_keys.txt`` format."""
    try:
        import ecdsa
    except ImportError:
        raise ImportError("ecdsa library required. Install with: pip install ecdsa")

    sk = ecdsa.SigningKey.generate(curve=ecdsa.NIST256p)
    vk = sk.verifying_key
    if vk is None:
        raise RuntimeError("Failed to generate signing key")

    sk_b64 = base64.b64encode(sk.to_der()).decode("ascii")
    vk_b64 = base64.b64encode(vk.to_der()).decode("ascii")
    os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
    with open(key_file, "w") as f:
        f.write(f"signing-key {sk_b64} {vk_b64}\n")
    print(f"Generated new signing key: {key_file}")
    return key_file
